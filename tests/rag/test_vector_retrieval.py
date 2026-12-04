"""Unit tests for exact vector retrieval and fixed fixtures."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from rag_anchor.rag.models import Chunk
from rag_anchor.rag.retrieval_models import RetrievalRequest
from rag_anchor.rag.vector_retrieval import (
    VECTOR_RETRIEVER_VERSION,
    FixedEmbeddingTable,
    InMemoryFixedVectorStore,
    VectorRetriever,
    build_fixed_vector_store,
    load_fixed_embedding_fixture,
)
from rag_anchor.rag.vector_store import VectorSearchRequest


@dataclass(frozen=True, slots=True)
class _StaticEmbedder:
    vector: tuple[float, ...]

    def embed_query(self, text: str) -> list[float]:
        del text
        return list(self.vector)


def _chunk(chunk_id: str, document_id: str, position: int = 0) -> Chunk:
    return Chunk(
        chunk_id=chunk_id,
        document_id=document_id,
        title=document_id,
        source_url=f"fixture://{document_id}",
        text=chunk_id,
        position=position,
        revision_id=f"rev-{document_id}",
    )


def test_vector_retriever_orders_by_similarity_and_respects_top_k() -> None:
    store = InMemoryFixedVectorStore(
        records={
            "a": ((1.0, 0.0), _chunk("a", "doc-a", 1)),
            "b": ((0.0, 1.0), _chunk("b", "doc-b", 1)),
        }
    )
    retriever = VectorRetriever(
        vector_store=store,
        embedder=_StaticEmbedder((1.0, 0.0)),
        knowledge_base_id="default",
        index_version_id="fixed-index",
    )
    result = retriever.retrieve(RetrievalRequest(question="q", top_k=1))
    assert result.retriever_version == VECTOR_RETRIEVER_VERSION
    assert not result.no_match
    assert [item.chunk.chunk_id for item in result.items] == ["a"]
    assert abs(result.items[0].score - 1.0) < 1e-9


def test_vector_retriever_applies_document_filter() -> None:
    store = InMemoryFixedVectorStore(
        records={
            "a": ((1.0, 0.0), _chunk("a", "doc-a")),
            "b": ((0.9, 0.1), _chunk("b", "doc-b")),
        }
    )
    retriever = VectorRetriever(
        vector_store=store,
        embedder=_StaticEmbedder((1.0, 0.0)),
        knowledge_base_id="default",
        index_version_id="fixed-index",
    )
    result = retriever.retrieve(
        RetrievalRequest(question="q", top_k=5, document_ids=("doc-b",))
    )
    assert [item.chunk.chunk_id for item in result.items] == ["b"]


def test_vector_retriever_stable_tie_break_by_position_then_id() -> None:
    store = InMemoryFixedVectorStore(
        records={
            "chunk-b": ((1.0, 0.0), _chunk("chunk-b", "doc", position=2)),
            "chunk-a": ((1.0, 0.0), _chunk("chunk-a", "doc", position=2)),
            "chunk-c": ((1.0, 0.0), _chunk("chunk-c", "doc", position=1)),
        }
    )
    retriever = VectorRetriever(
        vector_store=store,
        embedder=_StaticEmbedder((1.0, 0.0)),
        knowledge_base_id="default",
        index_version_id="fixed-index",
    )
    result = retriever.retrieve(RetrievalRequest(question="q", top_k=3))
    assert [item.chunk.chunk_id for item in result.items] == [
        "chunk-c",
        "chunk-a",
        "chunk-b",
    ]


def test_vector_retriever_empty_when_below_similarity_threshold() -> None:
    store = InMemoryFixedVectorStore(records={"a": ((1.0, 0.0), _chunk("a", "doc-a"))})
    retriever = VectorRetriever(
        vector_store=store,
        embedder=_StaticEmbedder((-1.0, 0.0)),
        knowledge_base_id="default",
        index_version_id="fixed-index",
        min_similarity=0.15,
    )
    result = retriever.retrieve(RetrievalRequest(question="q", top_k=3))
    assert result.no_match
    assert result.items == ()


def test_load_fixed_embedding_fixture_fails_fast_when_missing(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing.json"
    with pytest.raises(FileNotFoundError, match="missing"):
        load_fixed_embedding_fixture(missing)


def test_build_fixed_vector_store_requires_all_chunk_vectors() -> None:
    table = FixedEmbeddingTable(
        dimensions=2,
        model_key="evaluation-fixed",
        embedding_version="evaluation-fixed-v1",
        chunk_vectors={"a": (1.0, 0.0)},
        query_vectors={"q": (1.0, 0.0)},
    )
    with pytest.raises(ValueError, match="missing vectors"):
        build_fixed_vector_store([_chunk("a", "d"), _chunk("b", "d")], table)


def test_in_memory_store_scopes_knowledge_base() -> None:
    store = InMemoryFixedVectorStore(
        records={"a": ((1.0, 0.0), _chunk("a", "doc-a"))},
        knowledge_base_id="default",
    )
    assert (
        store.search(
            VectorSearchRequest(
                query_vector=(1.0, 0.0),
                knowledge_base_id="other",
                index_version_id="fixed-index",
                top_k=3,
                candidate_k=3,
            )
        )
        == ()
    )
