"""Query orchestration behind the HTTP interface."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Protocol

from rag_anchor.api.exceptions import DocumentImportError, IndexUnavailableError
from rag_anchor.config import get_settings
from rag_anchor.generation.citations import DefaultCitationValidator
from rag_anchor.generation.fake import FakeAnswerGenerator
from rag_anchor.generation.grounding import assert_publishable, ground_answer
from rag_anchor.generation.models import ValidatedAnswer
from rag_anchor.generation.provider import AnswerGenerator
from rag_anchor.providers.http_json import provider_deadline
from rag_anchor.rag.keyword_retrieval import KeywordRetriever
from rag_anchor.rag.models import QueryResult
from rag_anchor.rag.retrieval import chunk_documents
from rag_anchor.rag.retrieval_models import (
    AutomaticRetrieval,
    RetrievalRequest,
    Retriever,
)
from rag_anchor.rag.source import KnowledgeSource


class CloudConfirmation(Protocol):
    def __call__(
        self,
        kb_id: str,
        index_id: str,
        chunks: tuple[str, ...],
        *,
        deadline: float | None = None,
    ) -> None: ...


def _require_time(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise DocumentImportError("execution_timeout", 503)


class QueryService:
    """Coordinate a source, retriever, generator, and citation validator."""

    def __init__(
        self,
        source: KnowledgeSource,
        retriever: Retriever | None = None,
        answer_generator: AnswerGenerator | None = None,
        citation_validator: DefaultCitationValidator | None = None,
        *,
        default_knowledge_base_id: str | None = None,
        embedding_version: str | None = None,
        embedding_provider: str | None = None,
        embedding_model_key: str | None = None,
        answer_provider: str | None = None,
        confirm_cloud_snapshot: CloudConfirmation | None = None,
        confirm_document_scope: Callable[[str, str, tuple[str, ...]], None]
        | None = None,
        confirm_pilot_snapshot: Callable[[str, str, tuple[str, ...]], None]
        | None = None,
    ) -> None:
        settings = get_settings()
        self._default_knowledge_base_id = (
            default_knowledge_base_id or settings.default_knowledge_base_id
        )
        self._embedding_version = embedding_version or settings.embedding_version
        self._embedding_provider = embedding_provider or settings.embedding_provider
        self._embedding_model_key = embedding_model_key or settings.embedding_model_key
        self._answer_provider = answer_provider or settings.answer_provider
        self._confirm_cloud_snapshot = confirm_cloud_snapshot
        self._confirm_document_scope = confirm_document_scope
        self._confirm_pilot_snapshot = confirm_pilot_snapshot
        if retriever is None:
            chunks = chunk_documents(source.load_documents())
            self._retriever: Retriever = KeywordRetriever(chunks)
        else:
            self._retriever = retriever
        self._answer_generator = answer_generator or FakeAnswerGenerator()
        self._citation_validator = citation_validator or DefaultCitationValidator()

    @property
    def default_knowledge_base_id(self) -> str:
        return self._default_knowledge_base_id

    @property
    def retriever(self) -> Retriever:
        return self._retriever

    def query(
        self,
        question: str,
        top_k: int,
        *,
        knowledge_base_id: str | None = None,
        document_ids: tuple[str, ...] = (),
        subquery_pilot: bool = False,
        automatic_retrieval: AutomaticRetrieval | None = None,
        confirm_automatic: Callable[[str, str, tuple[str, ...]], None] | None = None,
        deadline: float | None = None,
    ) -> QueryResult:
        kb_id = knowledge_base_id or self._default_knowledge_base_id
        retrieval_started = time.perf_counter()
        _require_time(deadline)
        with provider_deadline(deadline):
            result = self._retriever.retrieve(
                RetrievalRequest(
                    question=question,
                    knowledge_base_id=kb_id,
                    top_k=top_k,
                    document_ids=document_ids,
                    subquery_pilot=subquery_pilot,
                    automatic_retrieval=automatic_retrieval,
                )
            )
        _require_time(deadline)
        retrieval_latency_ms = round(
            (time.perf_counter() - retrieval_started) * 1000.0, 3
        )
        evidence = result.items
        if document_ids and any(
            item.chunk.document_id not in document_ids for item in evidence
        ):
            raise IndexUnavailableError(
                "retrieval returned evidence outside the document scope"
            )
        confirm_scope = self._confirm_document_scope if document_ids else None
        confirm = confirm_automatic
        if confirm is None and confirm_scope is None and result.query_count > 1:
            confirm = self._confirm_pilot_snapshot
        retrieved_index_id = result.index_id
        cloud = self._confirm_cloud_snapshot
        if confirm_scope is not None and retrieved_index_id is None:
            raise IndexUnavailableError("scoped evidence has no published index")
        pilot_chunks = (
            tuple(item.chunk.chunk_id for item in evidence) if confirm or cloud else ()
        )
        if confirm is not None and retrieved_index_id is None:
            raise IndexUnavailableError("pilot evidence has no published index")

        def confirm_snapshot() -> None:
            if retrieved_index_id is None:
                return
            if confirm is not None:
                confirm(kb_id, retrieved_index_id, pilot_chunks)
            try:
                if cloud is not None:
                    cloud(kb_id, retrieved_index_id, pilot_chunks, deadline=deadline)
            except DocumentImportError:
                # Fresh local state can identify a stale selection. Preserve the
                # cloud failure when the selection is still current.
                if confirm_scope is not None:
                    confirm_scope(kb_id, retrieved_index_id, document_ids)
                raise
            if confirm_scope is not None:
                confirm_scope(kb_id, retrieved_index_id, document_ids)

        confirm_snapshot()
        _require_time(deadline)

        embedding_version = self._embedding_version
        last_embedding = getattr(self._retriever, "last_embedding_version", None)
        if isinstance(last_embedding, str):
            embedding_version = last_embedding
        if not evidence or result.no_match:
            return QueryResult(
                answer=None,
                evidence=(),
                no_answer=True,
                index_version_id=result.index_id,
                cited_chunks=(),
                retriever_version=result.retriever_version,
                embedding_version=embedding_version,
                embedding_provider=self._embedding_provider,
                embedding_model_key=self._embedding_model_key,
                answer_provider=self._answer_provider,
                retrieval_query_count=result.query_count,
                retrieval_latency_ms=retrieval_latency_ms,
            )

        gen_started = time.perf_counter()
        with provider_deadline(deadline):
            validated: ValidatedAnswer = assert_publishable(
                ground_answer(
                    self._answer_generator,
                    question,
                    evidence,
                    validator=self._citation_validator,
                )
            )
        _require_time(deadline)
        generation_latency_ms = round((time.perf_counter() - gen_started) * 1000.0, 3)
        confirm_snapshot()
        _require_time(deadline)
        generator_model_key = getattr(self._answer_generator, "model_key", None)
        if not isinstance(generator_model_key, str):
            generator_model_key = None
        return QueryResult(
            answer=validated.answer,
            evidence=evidence,
            no_answer=validated.no_answer,
            index_version_id=result.index_id,
            cited_chunks=validated.cited_chunks,
            retriever_version=result.retriever_version,
            embedding_version=embedding_version,
            generator_version=validated.generator_version,
            generator_model_key=generator_model_key,
            generation_latency_ms=generation_latency_ms,
            answer_model_evidence=validated.model_evidence,
            embedding_provider=self._embedding_provider,
            embedding_model_key=self._embedding_model_key,
            answer_provider=self._answer_provider,
            retrieval_query_count=result.query_count,
            retrieval_latency_ms=retrieval_latency_ms,
        )
