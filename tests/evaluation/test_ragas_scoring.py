"""Exercise the pinned RAGAS indicators with synthetic provider responses."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import Callable, Sequence

import httpx
import pytest

from rag_anchor.embeddings.provider import EmbeddingProvider
from rag_anchor.embeddings.remote import HttpJsonEmbeddingProvider
from rag_anchor.evaluation.ragas_scoring import RagasScorer
from rag_anchor.evaluation.scoring_config import JudgeSettings
from rag_anchor.evaluation.scoring_models import CaseScores, ScoreSample
from rag_anchor.providers.http_json import HttpJsonTransport
from rag_anchor.providers.identity import ModelEvidence, fake_evidence

REFERENCE = "归档记录保留 14 天。"
JUDGE = JudgeSettings(
    "https://scoring.invalid/v1", "synthetic-judge", "test-v1", "test-token"
)
WRONG = "归档记录保留 30 天。"


class SimilarEmbeddings:
    model_key = "synthetic-embedding"
    dimensions = 2
    embedding_version = "synthetic-v1"

    def embed_query(self, text: str) -> list[float]:
        assert text
        return [1.0, 0.0]

    def embed_query_observed(self, text: str) -> tuple[list[float], ModelEvidence]:
        return self.embed_query(text), fake_evidence("scoring-embedding", "test-v1")

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self.embed_query(text) for text in texts]


def completion_transport(
    replies: deque[dict[str, object]], *, snapshots: Sequence[str | None] = ()
) -> httpx.MockTransport:
    model_snapshots = deque(snapshots)

    def completion(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        assert json.loads(request.content)["model"] == JUDGE.model
        return httpx.Response(
            200,
            json={
                "id": "test",
                "object": "chat.completion",
                "created": 1,
                "model": JUDGE.model,
                "model_snapshot": model_snapshots.popleft()
                if model_snapshots
                else None,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(replies.popleft()),
                        },
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    return httpx.MockTransport(completion)


def evaluate(
    transport: httpx.MockTransport,
    sample: ScoreSample,
    *,
    authorize: Callable[[], None] | None = None,
    embeddings: EmbeddingProvider | None = None,
) -> CaseScores:
    async def run() -> CaseScores:
        async with RagasScorer(
            JUDGE, embeddings or SimilarEmbeddings(), transport=transport
        ) as scorer:
            if authorize is None:
                return await scorer.score(sample)
            return await scorer.score(sample, authorize=authorize)

    return asyncio.run(run())


@pytest.mark.parametrize(
    ("answer", "supported", "faithfulness", "correctness"),
    [
        (REFERENCE, 1, 1.0, 1.0),
        (WRONG, 0, 0.0, 0.25),
        ("请查看手册。", None, None, None),
    ],
)
def test_ragas_scores_facts_and_excludes_empty_claims(
    answer: str,
    supported: int | None,
    faithfulness: float | None,
    correctness: float | None,
) -> None:
    statement = {"statement": answer, "reason": "synthetic judgment"}
    claims: dict[str, object] = {
        "statements": [answer] if supported is not None else []
    }
    replies: deque[dict[str, object]] = deque([claims])
    if supported is not None:
        replies.append({"statements": [{**statement, "verdict": supported}]})
    replies.append(claims)
    if supported is not None:
        replies.extend(
            [
                {"statements": [REFERENCE]},
                {
                    "matches": [{"answer_id": 1, "reference_ids": [1]}]
                    if supported
                    else [],
                    "unsupported_answer_ids": [] if supported else [1],
                    "missing_reference_ids": [] if supported else [1],
                },
            ]
        )

    result = evaluate(
        completion_transport(replies),
        ScoreSample("保留多久？", answer, REFERENCE, (REFERENCE,)),
    )
    assert (result.faithfulness.value, result.answer_correctness.value) == (
        faithfulness,
        correctness,
    )
    assert not replies
    if supported is None:
        assert result.faithfulness.reason == "no_statements"
        assert result.answer_correctness.reason == "no_statements"


def test_ragas_provider_timeout_is_an_unavailable_score() -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("synthetic timeout", request=request)

    result = evaluate(
        httpx.MockTransport(timeout),
        ScoreSample("保留多久？", REFERENCE, REFERENCE, (REFERENCE,)),
    )
    assert result.faithfulness.value is None
    assert result.answer_correctness.value is None
    assert result.faithfulness.reason == "scoring_timeout"
    assert result.answer_correctness.reason == "scoring_timeout"


@pytest.mark.parametrize(
    ("invalid_verdict", "classification"),
    [
        (
            False,
            {"matches": [], "unsupported_answer_ids": [], "missing_reference_ids": []},
        ),
        (
            True,
            {
                "matches": [{"answer_id": 1, "reference_ids": [1]}],
                "unsupported_answer_ids": [2],
                "missing_reference_ids": [],
            },
        ),
    ],
)
def test_ragas_rejects_partial_or_invalid_fact_judgments(
    invalid_verdict: bool, classification: dict[str, object]
) -> None:
    supervised = "仅负责人可查看。"
    unsupported = "所有人均可查看。"
    unsupported_verdict = [
        {"statement": unsupported, "reason": "invalid status", "verdict": 2}
    ]
    replies = deque[dict[str, object]](
        [
            {"statements": [REFERENCE, unsupported]},
            {
                "statements": [
                    {"statement": REFERENCE, "reason": "confirmed", "verdict": 1},
                    *(unsupported_verdict if invalid_verdict else []),
                ]
            },
            {"statements": [REFERENCE, unsupported]},
            {"statements": [REFERENCE, supervised]},
            classification,
        ]
    )
    result = evaluate(
        completion_transport(replies),
        ScoreSample(
            "保留多久，谁可查看？",
            REFERENCE + unsupported,
            REFERENCE + supervised,
            (REFERENCE + supervised,),
        ),
    )
    assert result.faithfulness.reason == "invalid_score"
    assert result.answer_correctness.reason == "invalid_score"
    assert result.faithfulness.value is result.answer_correctness.value is None


def test_ragas_rechecks_authorization_before_next_model_request() -> None:
    replies = deque[dict[str, object]]([{"statements": [REFERENCE]}])

    def authorize() -> None:
        if not replies:
            raise PermissionError("synthetic revoked access")

    with pytest.raises(PermissionError, match="synthetic revoked"):
        evaluate(
            completion_transport(replies),
            ScoreSample("保留多久？", REFERENCE, REFERENCE, (REFERENCE,)),
            authorize=authorize,
        )
    assert not replies


def test_ragas_rechecks_authorization_before_embedding_retry() -> None:
    replies = deque[dict[str, object]](
        [
            {"statements": [REFERENCE]},
            {
                "statements": [
                    {"statement": REFERENCE, "reason": "confirmed", "verdict": 1}
                ]
            },
            {"statements": [REFERENCE]},
            {"statements": [REFERENCE]},
            {
                "matches": [{"answer_id": 1, "reference_ids": [1]}],
                "unsupported_answer_ids": [],
                "missing_reference_ids": [],
            },
        ]
    )
    attempts = 0

    def embedding(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503, json={})

    def authorize() -> None:
        if attempts:
            raise PermissionError("synthetic revoked access")

    with httpx.Client(transport=httpx.MockTransport(embedding)) as client:
        provider = HttpJsonEmbeddingProvider(
            model_key="synthetic-embedding",
            dimensions=2,
            embedding_version="synthetic-v1",
            remote_batch_size=1,
            transport=HttpJsonTransport(
                endpoint="https://embedding.invalid/embeddings",
                token="test-embedding-token",
                connect_timeout_seconds=1,
                read_timeout_seconds=1,
                total_timeout_seconds=3,
                max_retries=1,
                role="embedding",
                client=client,
            ),
        )
        with pytest.raises(PermissionError, match="synthetic revoked"):
            evaluate(
                completion_transport(replies),
                ScoreSample("保留多久？", REFERENCE, REFERENCE, (REFERENCE,)),
                authorize=authorize,
                embeddings=provider,
            )
    assert attempts == 1


def test_ragas_records_observed_deployments_per_metric() -> None:
    replies = deque[dict[str, object]](
        [
            {"statements": [REFERENCE]},
            {
                "statements": [
                    {"statement": REFERENCE, "reason": "confirmed", "verdict": 1}
                ]
            },
            {"statements": [REFERENCE]},
            {"statements": [REFERENCE]},
            {
                "matches": [{"answer_id": 1, "reference_ids": [1]}],
                "unsupported_answer_ids": [],
                "missing_reference_ids": [],
            },
        ]
    )
    result = evaluate(
        completion_transport(
            replies, snapshots=("first", "second", "second", "second", "second")
        ),
        ScoreSample("保留多久？", REFERENCE, REFERENCE, (REFERENCE,)),
    )
    assert result.faithfulness.value == result.answer_correctness.value == 1.0
    assert result.faithfulness.judge_evidence is not None
    assert result.faithfulness.judge_evidence.status == "conflict"
    assert result.answer_correctness.judge_evidence is not None
    assert result.answer_correctness.judge_evidence.status == "verified"
    assert result.answer_correctness.embedding_evidence is not None
    assert result.answer_correctness.embedding_evidence.status == "verified"
