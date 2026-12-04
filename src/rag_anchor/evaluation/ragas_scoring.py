"""RAGAS collections metrics with the configured judge and Embedding provider."""

from __future__ import annotations

import asyncio
import math
import os
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Self, cast

import httpx
from openai import APITimeoutError, AsyncOpenAI
from pydantic import BaseModel
from ragas.embeddings.base import BaseRagasEmbedding
from ragas.llms.base import InstructorBaseRagasLLM, llm_factory
from ragas.metrics.collections.answer_correctness.util import (
    StatementGeneratorOutput as CorrectnessStatements,
)
from ragas.metrics.collections.faithfulness.util import (
    StatementGeneratorOutput as FaithfulnessStatements,
)
from ragas.metrics.result import MetricResult

from rag_anchor.embeddings.provider import EmbeddingProvider, ObservedQueryEmbedder
from rag_anchor.embeddings.remote import HttpJsonEmbeddingProvider
from rag_anchor.evaluation.ragas_judgments import (
    CompleteAnswerCorrectness,
    CompleteFaithfulness,
    InvalidJudgment,
)
from rag_anchor.evaluation.scoring_config import CORRECTNESS_WEIGHTS, JudgeSettings
from rag_anchor.evaluation.scoring_models import CaseScores, MetricScore, ScoreSample
from rag_anchor.providers.identity import (
    ModelEvidence,
    evidence_coverage,
    provider_evidence,
)


class NoStatements(ValueError):
    """The judge extracted no facts to assess."""


class _Judge(InstructorBaseRagasLLM):
    def __init__(self, delegate: InstructorBaseRagasLLM) -> None:
        self.delegate = delegate

    def generate[T: BaseModel](self, prompt: str, response_model: type[T]) -> T:
        return self._check(self.delegate.generate(prompt, response_model))

    async def agenerate[T: BaseModel](self, prompt: str, response_model: type[T]) -> T:
        return self._check(await self.delegate.agenerate(prompt, response_model))

    @staticmethod
    def _check[T: BaseModel](result: T) -> T:
        # In 0.4.3 an empty extraction on either side gives full factuality credit.
        if isinstance(result, (CorrectnessStatements, FaithfulnessStatements)):
            if not any(statement.strip() for statement in result.statements):
                raise NoStatements
            if any(not statement.strip() for statement in result.statements):
                raise InvalidJudgment
        return result


@dataclass(slots=True)
class _MetricRequests:
    authorize: Callable[[], None] | None
    judge: list[ModelEvidence | None] = field(
        default_factory=list[ModelEvidence | None]
    )
    embedding: list[ModelEvidence | None] = field(
        default_factory=list[ModelEvidence | None]
    )
    interruption: Exception | None = None
    closed: bool = False

    def before_request(self) -> None:
        if self.closed:
            raise TimeoutError("scoring window ended")
        if self.interruption is not None:
            raise self.interruption
        if self.authorize is not None:
            try:
                self.authorize()
            except Exception as exc:
                # The SDK may wrap this error. Preserve it for the Worker.
                self.interruption = exc
                raise
        if self.closed:
            raise TimeoutError("scoring window ended")


_requests = ContextVar[_MetricRequests]("ragas_metric_requests")


async def _authorize_judge_request(_request: httpx.Request) -> None:
    _requests.get().before_request()


class _Embeddings(BaseRagasEmbedding):
    def __init__(self, provider: EmbeddingProvider) -> None:
        super().__init__()
        self.provider = provider

    def embed_text(self, text: str, **kwargs: Any) -> list[float]:
        requests = _requests.get()
        if isinstance(self.provider, HttpJsonEmbeddingProvider):
            vector, evidence = self.provider.embed_query_observed(
                text, before_request=requests.before_request
            )
        else:
            requests.before_request()
            if isinstance(self.provider, ObservedQueryEmbedder):
                vector, evidence = self.provider.embed_query_observed(text)
            else:
                vector, evidence = self.provider.embed_query(text), None
        requests.embedding.append(evidence)
        return vector

    async def aembed_text(self, text: str, **kwargs: Any) -> list[float]:
        return await asyncio.to_thread(self.embed_text, text)


async def _compute(call: Callable[[], Awaitable[MetricResult]]) -> MetricScore:
    try:
        async with asyncio.timeout(120):
            value = (await call()).value
    except NoStatements:
        return MetricScore(reason="no_statements")
    except InvalidJudgment:
        return MetricScore(reason="invalid_score")
    except Exception as exc:  # noqa: BLE001 - keep upstream text out of receipts
        cause: BaseException | None = exc
        while cause is not None:
            if isinstance(
                cause, (TimeoutError, APITimeoutError, httpx.TimeoutException)
            ):
                return MetricScore(reason="scoring_timeout")
            cause = cause.__cause__
        return MetricScore(reason="scoring_error")
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return MetricScore(reason="invalid_score")
    # The cosine term can make a wholly incorrect answer negative.
    return MetricScore(value=max(0.0, min(1.0, value)))


async def _measure(
    call: Callable[[], Awaitable[MetricResult]],
    authorize: Callable[[], None] | None,
) -> MetricScore:
    requests = _MetricRequests(authorize)
    token = _requests.set(requests)
    try:
        score = await _compute(call)
        if requests.interruption is not None:
            raise requests.interruption
        if score.value is not None:
            score.judge_evidence = evidence_coverage(requests.judge)
            if requests.embedding:
                score.embedding_evidence = evidence_coverage(requests.embedding)
        return score
    finally:
        # An embedding request running in a thread may reach a retry.
        requests.closed = True
        _requests.reset(token)


class RagasScorer:
    def __init__(
        self,
        settings: JudgeSettings,
        embeddings: EmbeddingProvider,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not settings.token:
            raise ValueError("RAGAS judge credentials are missing")
        os.environ["RAGAS_DO_NOT_TRACK"] = "true"
        timeout = httpx.Timeout(30.0, connect=5.0)
        self.settings = settings
        self.client = AsyncOpenAI(
            api_key=settings.token,
            base_url=settings.base_url,
            max_retries=0,
            timeout=timeout,
            http_client=httpx.AsyncClient(
                transport=transport,
                timeout=timeout,
                follow_redirects=False,
                event_hooks={
                    "request": [_authorize_judge_request],
                    "response": [self._observe_judge],
                },
            ),
        )
        judge = _Judge(llm_factory(settings.model, client=self.client, max_tokens=4096))
        self.faithfulness = CompleteFaithfulness(llm=judge)
        self.correctness = CompleteAnswerCorrectness(
            llm=judge,
            embeddings=_Embeddings(embeddings),
            weights=list(CORRECTNESS_WEIGHTS),
        )

    async def _observe_judge(self, response: httpx.Response) -> None:
        if not response.is_success:
            return
        await response.aread()
        try:
            body: object = response.json()
        except ValueError:
            body = None
        snapshot = (
            cast(dict[str, object], body).get("model_snapshot")
            if isinstance(body, dict)
            else None
        )
        _requests.get().judge.append(
            provider_evidence(
                "openai",
                snapshot,
                model=self.settings.model,
                endpoint=self.settings.base_url,
            )
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.client.close()

    async def score(
        self,
        sample: ScoreSample,
        previous: CaseScores | None = None,
        *,
        authorize: Callable[[], None] | None = None,
    ) -> CaseScores:
        faithfulness = previous.faithfulness if previous else MetricScore()
        correctness = previous.answer_correctness if previous else MetricScore()
        if faithfulness.value is None:
            faithfulness = await _measure(
                lambda: self.faithfulness.ascore(
                    sample.question, sample.answer, list(sample.contexts)
                ),
                authorize,
            )
        if correctness.value is None:
            correctness = await _measure(
                lambda: self.correctness.ascore(
                    sample.question, sample.answer, sample.reference
                ),
                authorize,
            )
        return CaseScores(faithfulness=faithfulness, answer_correctness=correctness)
