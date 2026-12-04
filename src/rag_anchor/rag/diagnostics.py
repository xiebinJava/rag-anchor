"""Server-authoritative retrieval diagnostics (admin inspect path)."""

from __future__ import annotations

import time
from dataclasses import dataclass

from rag_anchor.generation.citations import DefaultCitationValidator
from rag_anchor.generation.grounding import assert_publishable, ground_answer
from rag_anchor.generation.models import ValidatedAnswer
from rag_anchor.rag.models import RetrievedChunk
from rag_anchor.rag.query import QueryService
from rag_anchor.rag.retrieval_models import RetrievalRequest, Retriever


@dataclass(frozen=True, slots=True)
class DiagnosticCitation:
    """Public citation fields plus internal revision identity."""

    document_id: str
    revision_id: str
    title: str
    source_url: str
    chunk_id: str
    position: int
    snippet: str


@dataclass(frozen=True, slots=True)
class RetrievalInspection:
    """Complete diagnostic view for one admin retrieval inspect call."""

    answer: str | None
    citations: tuple[DiagnosticCitation, ...]
    no_answer: bool
    items: tuple[RetrievedChunk, ...]
    retriever_version: str
    total_candidates: int
    no_match: bool
    candidate_k: int
    top_k: int
    latency_ms: float
    embedding_provider: str | None
    embedding_model_key: str | None
    embedding_version: str | None


def _citation_from_chunk(item: RetrievedChunk) -> DiagnosticCitation:
    chunk = item.chunk
    return DiagnosticCitation(
        document_id=chunk.document_id,
        revision_id=chunk.revision_id,
        title=chunk.title,
        source_url=chunk.source_url,
        chunk_id=chunk.chunk_id,
        position=chunk.position,
        snippet=chunk.text,
    )


class RetrievalDiagnostics:
    """Orchestrate retrieval + grounding for admin diagnostics.

    Reuses ``QueryService`` retriever/metadata and the same grounding path as
    public query. Measures end-to-end ``latency_ms`` without changing
    ``QueryResult``.
    """

    def __init__(self, query_service: QueryService) -> None:
        self._query_service = query_service

    def inspect(
        self,
        question: str,
        top_k: int,
        *,
        candidate_k: int = 20,
        knowledge_base_id: str | None = None,
    ) -> RetrievalInspection:
        if not 1 <= top_k <= 5:
            raise ValueError("top_k must be between 1 and 5")
        if not 1 <= candidate_k <= 50:
            raise ValueError("candidate_k must be between 1 and 50")

        started = time.perf_counter()
        qs = self._query_service
        kb_id = knowledge_base_id or qs.default_knowledge_base_id
        retriever: Retriever = qs.retriever
        result = retriever.retrieve(
            RetrievalRequest(
                question=question,
                knowledge_base_id=kb_id,
                top_k=top_k,
                candidate_k=candidate_k,
            )
        )

        embedding_version = getattr(qs, "_embedding_version", None)
        last_embedding = getattr(retriever, "last_embedding_version", None)
        if isinstance(last_embedding, str):
            embedding_version = last_embedding
        embedding_provider = getattr(qs, "_embedding_provider", None)
        embedding_model_key = getattr(qs, "_embedding_model_key", None)
        if not isinstance(embedding_version, str):
            embedding_version = None
        if not isinstance(embedding_provider, str):
            embedding_provider = None
        if not isinstance(embedding_model_key, str):
            embedding_model_key = None

        evidence = result.items
        if not evidence or result.no_match:
            latency_ms = round((time.perf_counter() - started) * 1000.0, 3)
            return RetrievalInspection(
                answer=None,
                citations=(),
                no_answer=True,
                items=(),
                retriever_version=result.retriever_version,
                total_candidates=result.total_candidates,
                no_match=True,
                candidate_k=candidate_k,
                top_k=top_k,
                latency_ms=latency_ms,
                embedding_provider=embedding_provider,
                embedding_model_key=embedding_model_key,
                embedding_version=embedding_version,
            )

        generator = getattr(qs, "_answer_generator", None)
        if generator is None or not hasattr(generator, "generate"):
            raise TypeError("QueryService is missing an answer generator")
        validator = getattr(qs, "_citation_validator", None)
        if not isinstance(validator, DefaultCitationValidator):
            validator = DefaultCitationValidator()

        validated: ValidatedAnswer = assert_publishable(
            ground_answer(
                generator,
                question,
                evidence,
                validator=validator,
            )
        )
        citations = tuple(_citation_from_chunk(item) for item in validated.cited_chunks)
        latency_ms = round((time.perf_counter() - started) * 1000.0, 3)
        return RetrievalInspection(
            answer=validated.answer,
            citations=citations,
            no_answer=validated.no_answer,
            items=evidence,
            retriever_version=result.retriever_version,
            total_candidates=result.total_candidates,
            no_match=result.no_match,
            candidate_k=candidate_k,
            top_k=top_k,
            latency_ms=latency_ms,
            embedding_provider=embedding_provider,
            embedding_model_key=embedding_model_key,
            embedding_version=embedding_version,
        )
