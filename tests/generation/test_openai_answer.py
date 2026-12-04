"""Offline contract tests for the OpenAI Responses answer adapter."""

from __future__ import annotations

import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest

from rag_anchor.config import Settings
from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer
from rag_anchor.generation.openai import build_openai_answer_generator
from rag_anchor.generation.provider import AnswerGenerator, AnswerProviderError
from rag_anchor.providers.http_json import HttpJsonTransport
from rag_anchor.rag.models import Chunk, RetrievedChunk
from rag_anchor.rag.query import QueryService
from rag_anchor.rag.source import default_fixture_source

_ENDPOINT = "https://example.invalid/v1/responses"
_TOKEN = "synthetic-answer-token"
_MODEL = "gpt-6-sol"
_VERSION = "openai-responses-test-v1"
_QUESTION = "How long is the support period?"
_CHUNK = Chunk(
    chunk_id="support-policy-1",
    document_id="support-policy",
    title="Support policy",
    source_url="fixture://support-policy",
    text="The support period is 30 days.",
    position=1,
    revision_id="revision-1",
)


@contextmanager
def _generator(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    max_retries: int = 0,
) -> Generator[AnswerGenerator]:
    settings = Settings(
        database_url="postgresql+psycopg://unused",
        answer_provider="openai",
        answer_endpoint=_ENDPOINT,
        answer_token=_TOKEN,
        answer_model_key=_MODEL,
        answer_version=_VERSION,
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        transport = HttpJsonTransport(
            endpoint=_ENDPOINT,
            token=_TOKEN,
            connect_timeout_seconds=1,
            read_timeout_seconds=2,
            total_timeout_seconds=3,
            max_retries=max_retries,
            role="embedding" if max_retries else "answer",
            client=client,
        )
        yield build_openai_answer_generator(settings, transport=transport)


def _completed_response(answer: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": "completed",
        "output": [
            {"type": "reasoning", "summary": []},
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {"type": "output_text", "text": json.dumps(answer)},
                ],
            },
        ],
    }


def _request(*, max_tokens: int | None = None) -> AnswerRequest:
    return AnswerRequest(
        question=_QUESTION,
        evidence=(RetrievedChunk(chunk=_CHUNK, score=0.9),),
        max_tokens=max_tokens,
    )


def test_openai_generates_a_cited_answer_from_responses_output() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url == _ENDPOINT
        assert request.headers["Authorization"] == f"Bearer {_TOKEN}"
        body = json.loads(request.content)
        assert body["model"] == _MODEL
        assert body["store"] is False
        assert body["max_output_tokens"] == 128
        assert body["reasoning"] == {"effort": "none"}
        assert "A single supplied source is enough" in body["instructions"]
        assert "if there are other versions" in body["instructions"]
        assert json.loads(body["input"]) == {
            "question": _QUESTION,
            "evidence": [
                {
                    "chunk_id": "support-policy-1",
                    "document_title": "Support policy",
                    "text": _CHUNK.text,
                }
            ],
        }
        response_format = body["text"]["format"]
        assert response_format["type"] == "json_schema"
        assert response_format["strict"] is True
        assert set(response_format["schema"]["required"]) == {
            "answer",
            "citation_chunk_ids",
            "no_answer",
        }
        return httpx.Response(
            200,
            json=_completed_response(
                {
                    "answer": "30 days.",
                    "citation_chunk_ids": ["support-policy-1"],
                    "no_answer": False,
                }
            ),
        )

    with _generator(handler) as generator:
        generated = generator.generate(_request(max_tokens=128))

    assert generated == GeneratedAnswer(
        answer="30 days.",
        citation_chunk_ids=("support-policy-1",),
        no_answer=False,
        generator_version=_VERSION,
    )


def test_openai_completed_no_answer_is_a_normal_result() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["max_output_tokens"] > 0
        return httpx.Response(
            200,
            json=_completed_response(
                {"answer": None, "citation_chunk_ids": [], "no_answer": True}
            ),
        )

    with _generator(handler) as generator:
        assert generator.generate(_request()) == GeneratedAnswer(
            answer=None,
            citation_chunk_ids=(),
            no_answer=True,
            generator_version=_VERSION,
        )


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        pytest.param(
            {"status": "incomplete", "output": []},
            "response_incomplete",
            id="truncated",
        ),
        pytest.param(
            {"status": "failed", "output": []}, "response_incomplete", id="failed"
        ),
        pytest.param(
            {
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "refusal", "refusal": "offline-refusal"}],
                    },
                ],
            },
            "provider_refusal",
            id="refusal",
        ),
        pytest.param(
            {
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "not JSON"}],
                    },
                ],
            },
            "invalid_response",
            id="unparseable",
        ),
        pytest.param(
            {"status": "completed", "output": [{"type": "reasoning"}]},
            "invalid_response",
            id="empty",
        ),
        pytest.param(
            _completed_response({"answer": "30 days.", "no_answer": False}),
            "invalid_citation",
            id="missing-citations",
        ),
        pytest.param(
            _completed_response(
                {
                    "answer": "30 days.",
                    "citation_chunk_ids": ["support-policy-1", "another-library"],
                    "no_answer": False,
                }
            ),
            "invalid_citation",
            id="outside-evidence",
        ),
    ],
)
def test_invalid_openai_responses_raise_a_provider_error(
    payload: dict[str, Any],
    reason: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json=payload)

    with _generator(handler) as generator, pytest.raises(AnswerProviderError) as error:
        generator.generate(_request())

    assert error.value.reason == reason


@pytest.mark.parametrize("fault", ["rate_limited", "timeout"])
def test_openai_response_transport_failures_attempt_a_single_request(
    fault: str,
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if fault == "timeout":
            raise httpx.ReadTimeout("offline timeout", request=request)
        return httpx.Response(429, json={"error": {"message": "offline limit"}})

    with _generator(handler, max_retries=2) as generator:
        with pytest.raises(AnswerProviderError, match=fault):
            generator.generate(_request())

    assert calls == 1


def test_query_without_evidence_skips_openai_generation() -> None:
    def unexpected_request(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Unexpected answer request to {request.url.path}")

    with _generator(unexpected_request) as generator:
        service = QueryService(default_fixture_source(), answer_generator=generator)
        result = service.query("whirlescope_81967", top_k=3)

    assert result.no_answer is True
    assert result.answer is None
    assert result.cited_chunks == ()


def test_openai_requests_partial_answer_with_only_supported_citations() -> None:
    question = (
        "How long is the support period, and how many tickets did our team "
        "receive yesterday?"
    )
    partial = "Support lasts 30 days. The supplied evidence gives no ticket count."

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert json.loads(body["input"])["question"] == question
        instructions = body["instructions"]
        assert "answer each independently answerable part" in instructions
        assert "identify each unanswered part" in instructions
        assert "cite only chunks that support what you answered" in instructions
        assert "only when no requested part can be answered" in instructions
        return httpx.Response(
            200,
            json=_completed_response(
                {
                    "answer": partial,
                    "citation_chunk_ids": [_CHUNK.chunk_id],
                    "no_answer": False,
                }
            ),
        )

    with _generator(handler) as generator:
        generated = generator.generate(
            AnswerRequest(
                question=question,
                evidence=(RetrievedChunk(chunk=_CHUNK, score=0.9),),
            )
        )

    assert generated == GeneratedAnswer(
        answer=partial,
        citation_chunk_ids=(_CHUNK.chunk_id,),
        no_answer=False,
        generator_version=_VERSION,
    )


def test_openai_requests_no_answer_when_all_referents_lack_context() -> None:
    question = "When will it stop, and who triggered that?"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert json.loads(body["input"])["question"] == question
        instructions = " ".join(body["instructions"].split())
        assert "cannot supply a missing referent" in instructions
        assert "treat that part as unanswerable" in instructions
        assert (
            "Do not give a hypothetical answer about a guessed referent" in instructions
        )
        return httpx.Response(
            200,
            json=_completed_response(
                {"answer": None, "citation_chunk_ids": [], "no_answer": True}
            ),
        )

    with _generator(handler) as generator:
        generated = generator.generate(
            AnswerRequest(
                question=question,
                evidence=(RetrievedChunk(chunk=_CHUNK, score=0.9),),
            )
        )

    assert generated.no_answer is True
    assert generated.answer is None
    assert generated.citation_chunk_ids == ()
