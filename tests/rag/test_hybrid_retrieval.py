"""Unit tests for keyword + hybrid RRF fusion."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from rag_anchor.rag.hybrid_retrieval import HYBRID_RETRIEVER_VERSION, HybridRetriever
from rag_anchor.rag.keyword_retrieval import KEYWORD_RETRIEVER_VERSION, KeywordRetriever
from rag_anchor.rag.models import Chunk, RetrievedChunk
from rag_anchor.rag.ranking import reciprocal_rank_fusion
from rag_anchor.rag.retrieval import chunk_documents
from rag_anchor.rag.retrieval_models import RetrievalRequest, RetrievalResult
from rag_anchor.rag.source import MarkdownFixtureSource


def _chunk(chunk_id: str, document_id: str, text: str, position: int = 1) -> Chunk:
    return Chunk(
        chunk_id=chunk_id,
        document_id=document_id,
        title=document_id,
        source_url=f"fixture://{document_id}",
        text=text,
        position=position,
        revision_id=f"memory:{document_id}",
    )


@dataclass(frozen=True, slots=True)
class _StaticRetriever:
    items: tuple[RetrievedChunk, ...]
    version: str = "static-v1"

    def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        items = self.items[: request.top_k]
        return RetrievalResult(
            items=items,
            retriever_version=self.version,
            total_candidates=len(self.items),
            no_match=len(items) == 0,
        )


def test_keyword_retriever_preserves_lexical_behavior() -> None:
    root = Path(__file__).resolve().parents[2] / "fixtures" / "evaluation"
    chunks = chunk_documents(MarkdownFixtureSource(root).load_documents())
    retriever = KeywordRetriever(chunks)
    result = retriever.retrieve(
        RetrievalRequest(
            question=(
                "RAG_ANCHOR_CHUNK_SIZE RAG_ANCHOR_CHUNK_OVERLAP configuration keys"
            ),
            top_k=1,
        )
    )
    assert result.retriever_version == KEYWORD_RETRIEVER_VERSION
    assert not result.no_match
    assert result.items[0].chunk.document_id == "technical-identifiers"


def test_keyword_retriever_identifier_heavy_fallback() -> None:
    chunks = (
        _chunk("id-1", "tech", "MarkdownFixtureSource QueryService loader"),
        _chunk("id-2", "other", "unrelated garden tomatoes"),
    )
    result = KeywordRetriever(chunks).retrieve(
        RetrievalRequest(question="MarkdownFixtureSource QueryService", top_k=2)
    )
    assert [item.chunk.chunk_id for item in result.items] == ["id-1"]


def test_rrf_fusion_prefers_consensus_and_stable_ties() -> None:
    left = (
        RetrievedChunk(chunk=_chunk("a", "d", "a", 1), score=10.0),
        RetrievedChunk(chunk=_chunk("b", "d", "b", 2), score=9.0),
    )
    right = (
        RetrievedChunk(chunk=_chunk("b", "d", "b", 2), score=8.0),
        RetrievedChunk(chunk=_chunk("a", "d", "a", 1), score=7.0),
    )
    fused = reciprocal_rank_fusion((left, right), k=60)
    assert [item.chunk.chunk_id for item in fused[:2]] == ["a", "b"] or [
        item.chunk.chunk_id for item in fused[:2]
    ] == ["b", "a"]
    # Equal RRF for a and b (ranks 1+2 both ways); tie-break by position.
    assert fused[0].chunk.position <= fused[1].chunk.position


def test_hybrid_retriever_reports_fusion_version_and_top_k() -> None:
    vector_items = (
        RetrievedChunk(chunk=_chunk("v1", "doc", "vector one", 1), score=0.9),
        RetrievedChunk(chunk=_chunk("v2", "doc", "vector two", 2), score=0.8),
        RetrievedChunk(chunk=_chunk("shared", "doc", "shared", 3), score=0.7),
    )
    keyword_items = (
        RetrievedChunk(chunk=_chunk("shared", "doc", "shared", 3), score=5.0),
        RetrievedChunk(chunk=_chunk("k1", "doc", "keyword", 4), score=4.0),
    )
    hybrid = HybridRetriever(
        vector_retriever=_StaticRetriever(vector_items),
        keyword_retriever=_StaticRetriever(keyword_items),
    )
    result = hybrid.retrieve(RetrievalRequest(question="q", top_k=2, candidate_k=10))
    assert result.retriever_version == HYBRID_RETRIEVER_VERSION
    assert len(result.items) == 2
    assert result.items[0].chunk.chunk_id == "shared"


def test_hybrid_keeps_top_single_channel_hits_above_shared_tail() -> None:
    vector_only = tuple(
        _chunk(f"vector-{rank}", "doc", "semantic match", rank) for rank in range(1, 11)
    )
    keyword_only = tuple(
        _chunk(f"keyword-{rank}", "doc", "exact match", rank + 10)
        for rank in range(1, 11)
    )
    shared_tail = tuple(
        _chunk(f"shared-{rank}", "doc", "weak match", rank + 20) for rank in range(1, 6)
    )
    hybrid = HybridRetriever(
        vector_retriever=_StaticRetriever(
            tuple(
                RetrievedChunk(chunk, score=1.0) for chunk in vector_only + shared_tail
            )
        ),
        keyword_retriever=_StaticRetriever(
            tuple(
                RetrievedChunk(chunk, score=1.0) for chunk in keyword_only + shared_tail
            )
        ),
    )

    result = hybrid.retrieve(RetrievalRequest(question="q", top_k=5, candidate_k=20))

    assert {item.chunk.chunk_id for item in result.items[:2]} == {
        "vector-1",
        "keyword-1",
    }


def test_hybrid_keeps_precise_field_values_from_both_retrieval_channels() -> None:
    shared = tuple(
        RetrievedChunk(
            _chunk(
                f"generic-{rank}",
                "doc",
                "Changing mode affects both outcomes. mode=30 is deprecated.",
                rank,
            ),
            score=1.0,
        )
        for rank in range(1, 6)
    )
    overview = RetrievedChunk(
        _chunk("overview", "doc", "The previous mode=3 supports archived entries.", 6),
        score=1.0,
    )
    contract = RetrievedChunk(
        _chunk("contract", "doc", "For mode == 3, a note is rejected with code 47.", 7),
        score=1.0,
    )
    example = RetrievedChunk(
        _chunk("example", "doc", "Example settings: mode=3.", 8),
        score=1.0,
    )
    hybrid = HybridRetriever(
        vector_retriever=_StaticRetriever((overview, *shared, example)),
        keyword_retriever=_StaticRetriever((*shared, example, contract)),
    )

    question = "Can the client still send mode 3, and what if mode=3 includes a note?"
    result = hybrid.retrieve(RetrievalRequest(question=question, top_k=5))

    assert {item.chunk.chunk_id for item in result.items} == {
        "generic-1",
        "generic-2",
        "generic-3",
        "overview",
        "contract",
    }
    control = hybrid.retrieve(RetrievalRequest(question="How do modes work?", top_k=5))
    assert [item.chunk.chunk_id for item in control.items] == [
        item.chunk.chunk_id for item in shared
    ]


def test_field_values_leave_room_for_other_evidence_in_a_double_question() -> None:
    passages = (
        _chunk("approval", "policy", "The release manager approves jobs.", 1),
        _chunk("overview", "policy", "Authorization and archive settings.", 2),
        _chunk("retention", "policy", "Archived jobs are retained for 30 days.", 3),
        _chunk("setup", "policy", "Submit the request in the console.", 4),
        _chunk("receipt", "policy", "Successful jobs emit a receipt.", 5),
        _chunk("ui-demo", "example", "Set mode=3 to open the old panel.", 6),
        _chunk("cli-demo", "example", "Set mode=3 to print the current status.", 7),
        _chunk("sdk-demo", "example", "Set mode=3 to preview the setup.", 8),
    )
    lane = _StaticRetriever(tuple(RetrievedChunk(chunk, 1.0) for chunk in passages))
    result = HybridRetriever(lane, lane).retrieve(
        RetrievalRequest(
            question="For mode 3, who approves the job, and how long is it archived?",
            top_k=5,
        )
    )
    assert {"approval", "retention"} <= {item.chunk.chunk_id for item in result.items}
