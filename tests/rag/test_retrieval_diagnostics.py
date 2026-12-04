"""Unit tests for server-authoritative retrieval diagnostics."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from rag_anchor.generation.fake import FakeAnswerGenerator
from rag_anchor.rag.diagnostics import RetrievalDiagnostics, RetrievalInspection
from rag_anchor.rag.hybrid_retrieval import HybridRetriever
from rag_anchor.rag.models import Chunk, RetrievedChunk
from rag_anchor.rag.query import QueryService
from rag_anchor.rag.retrieval_models import (
    RetrievalRequest,
    RetrievalResult,
    Retriever,
)


def _chunk(
    chunk_id: str,
    document_id: str,
    text: str,
    position: int,
    *,
    revision_id: str | None = None,
) -> Chunk:
    return Chunk(
        chunk_id=chunk_id,
        document_id=document_id,
        title=f"Title {document_id}",
        source_url=f"fixture://{document_id}",
        text=text,
        position=position,
        revision_id=revision_id or f"rev-{document_id}",
    )


@dataclass(slots=True)
class _RecordingRetriever:
    items: tuple[RetrievedChunk, ...]
    version: str = "recording-v1"
    last_request: RetrievalRequest | None = None

    def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        self.last_request = request
        items = self.items[: request.top_k]
        return RetrievalResult(
            items=items,
            retriever_version=self.version,
            total_candidates=len(self.items),
            no_match=len(items) == 0,
        )


@dataclass(frozen=True, slots=True)
class _EmptySource:
    def load_documents(self) -> tuple[object, ...]:
        return ()


def _query_service(retriever: Retriever) -> QueryService:
    return QueryService(
        source=_EmptySource(),  # type: ignore[arg-type]
        retriever=retriever,
        answer_generator=FakeAnswerGenerator(),
        embedding_version="emb-test-v1",
        embedding_provider="fake",
        embedding_model_key="fake-emb",
        default_knowledge_base_id="kb-default",
    )


def test_inspect_propagates_candidate_k_and_defaults() -> None:
    items = (
        RetrievedChunk(
            chunk=_chunk("c1", "d1", "PostgreSQL stores data", 1), score=1.0
        ),
        RetrievedChunk(chunk=_chunk("c2", "d1", "other", 2), score=0.5),
    )
    retriever = _RecordingRetriever(items)
    diagnostics = RetrievalDiagnostics(_query_service(retriever))

    result = diagnostics.inspect(question="PostgreSQL", top_k=1)
    assert isinstance(result, RetrievalInspection)
    assert result.candidate_k == 20
    assert result.top_k == 1
    assert retriever.last_request is not None
    assert retriever.last_request.candidate_k == 20
    assert retriever.last_request.top_k == 1

    retriever2 = _RecordingRetriever(items)
    diagnostics2 = RetrievalDiagnostics(_query_service(retriever2))
    result2 = diagnostics2.inspect(question="PostgreSQL", top_k=2, candidate_k=7)
    assert result2.candidate_k == 7
    assert retriever2.last_request is not None
    assert retriever2.last_request.candidate_k == 7
    assert retriever2.last_request.top_k == 2


def test_inspect_hybrid_child_receives_max_top_k_candidate_k() -> None:
    shared = _chunk("shared", "doc", "shared evidence", 3)
    vector_items = (
        RetrievedChunk(chunk=_chunk("v1", "doc", "vector one", 1), score=0.9),
        RetrievedChunk(chunk=_chunk("v2", "doc", "vector two", 2), score=0.8),
        RetrievedChunk(chunk=shared, score=0.7),
    )
    keyword_items = (
        RetrievedChunk(chunk=shared, score=5.0),
        RetrievedChunk(chunk=_chunk("k1", "doc", "keyword", 4), score=4.0),
    )
    vector = _RecordingRetriever(vector_items, version="vector-v1")
    keyword = _RecordingRetriever(keyword_items, version="keyword-v1")
    hybrid = HybridRetriever(vector_retriever=vector, keyword_retriever=keyword)
    diagnostics = RetrievalDiagnostics(_query_service(hybrid))

    result = diagnostics.inspect(question="shared", top_k=1, candidate_k=3)
    assert vector.last_request is not None
    assert keyword.last_request is not None
    assert vector.last_request.top_k == 3  # max(1, 3)
    assert keyword.last_request.top_k == 3
    assert result.total_candidates == 4  # deduped fused count
    assert len(result.items) == 1
    assert result.items[0].chunk.chunk_id == "shared"


def test_inspect_reports_revision_identity_citations_and_latency() -> None:
    chunk = _chunk(
        "c-pg",
        "baseline",
        "RAGAnchor uses PostgreSQL.",
        1,
        revision_id="rev-baseline-1",
    )
    retriever = _RecordingRetriever(
        (RetrievedChunk(chunk=chunk, score=2.5),),
        version="kw-v1",
    )
    diagnostics = RetrievalDiagnostics(_query_service(retriever))

    result = diagnostics.inspect(question="PostgreSQL", top_k=1, candidate_k=5)
    assert result.no_match is False
    assert result.no_answer is False
    assert result.answer is not None
    assert "PostgreSQL" in result.answer
    assert result.retriever_version == "kw-v1"
    assert result.embedding_provider == "fake"
    assert result.embedding_model_key == "fake-emb"
    assert result.embedding_version == "emb-test-v1"
    assert result.latency_ms >= 0.0
    assert isinstance(result.latency_ms, float)
    assert len(result.citations) == 1
    citation = result.citations[0]
    assert citation.document_id == "baseline"
    assert citation.revision_id == "rev-baseline-1"
    assert citation.chunk_id == "c-pg"
    assert citation.position == 1
    assert citation.snippet == chunk.text
    assert citation.title == "Title baseline"
    assert citation.source_url == "fixture://baseline"
    assert result.items[0].score == 2.5


def test_inspect_tie_order_matches_rrf_position_then_chunk_id() -> None:
    """Equal fusion scores keep position then chunk_id order (not confidence)."""

    left = (
        RetrievedChunk(chunk=_chunk("a", "d", "a", 1), score=10.0),
        RetrievedChunk(chunk=_chunk("b", "d", "b", 2), score=9.0),
    )
    right = (
        RetrievedChunk(chunk=_chunk("b", "d", "b", 2), score=8.0),
        RetrievedChunk(chunk=_chunk("a", "d", "a", 1), score=7.0),
    )
    hybrid = HybridRetriever(
        vector_retriever=_RecordingRetriever(left),
        keyword_retriever=_RecordingRetriever(right),
    )
    diagnostics = RetrievalDiagnostics(_query_service(hybrid))
    result = diagnostics.inspect(question="q", top_k=2, candidate_k=10)
    assert [item.chunk.chunk_id for item in result.items] == ["a", "b"]
    assert result.items[0].chunk.position <= result.items[1].chunk.position


def test_inspect_rejects_out_of_range_candidate_k_and_top_k() -> None:
    diagnostics = RetrievalDiagnostics(_query_service(_RecordingRetriever(())))
    with pytest.raises(ValueError):
        diagnostics.inspect(question="q", top_k=0)
    with pytest.raises(ValueError):
        diagnostics.inspect(question="q", top_k=6)
    with pytest.raises(ValueError):
        diagnostics.inspect(question="q", top_k=1, candidate_k=0)
    with pytest.raises(ValueError):
        diagnostics.inspect(question="q", top_k=1, candidate_k=51)
