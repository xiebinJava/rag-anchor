"""Exact vector retrieval over a VectorStore plus embedding provider."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, cast

from rag_anchor.embeddings.provider import ObservedQueryEmbedder
from rag_anchor.rag.models import Chunk, RetrievedChunk
from rag_anchor.rag.retrieval_models import RetrievalRequest, RetrievalResult
from rag_anchor.rag.vector_store import VectorSearchRequest, VectorStore

VECTOR_RETRIEVER_VERSION = "vector-exact-v1"
DEFAULT_MIN_SIMILARITY = 0.0


class QueryEmbedder(Protocol):
    """Minimal embedding seam used by vector retrieval."""

    def embed_query(self, text: str) -> list[float]: ...


@dataclass(frozen=True, slots=True)
class VectorRetriever:
    """Embed the question and run scoped exact nearest-neighbor search."""

    vector_store: VectorStore
    embedder: QueryEmbedder
    knowledge_base_id: str
    index_version_id: str
    version: str = VECTOR_RETRIEVER_VERSION
    min_similarity: float = DEFAULT_MIN_SIMILARITY

    def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        kb_id = request.knowledge_base_id or self.knowledge_base_id
        if isinstance(self.embedder, ObservedQueryEmbedder):
            raw_vector, evidence = self.embedder.embed_query_observed(request.question)
        else:
            raw_vector, evidence = self.embedder.embed_query(request.question), None
        dimensions = getattr(self.embedder, "dimensions", None)
        if isinstance(dimensions, int) and len(raw_vector) != dimensions:
            from rag_anchor.embeddings.provider import ProviderIndexIncompatibleError

            raise ProviderIndexIncompatibleError(
                "query embedding length does not match provider dimensions"
            )
        query_vector = tuple(float(value) for value in raw_vector)
        search_request = VectorSearchRequest(
            query_vector=query_vector,
            knowledge_base_id=kb_id,
            index_version_id=self.index_version_id,
            top_k=max(request.top_k, request.candidate_k),
            candidate_k=request.candidate_k,
            document_ids=request.document_ids,
            active_only=request.active_only,
        )
        candidates = self.vector_store.search(search_request)
        filtered = tuple(
            item for item in candidates if item.score >= self.min_similarity
        )
        items = filtered[: request.top_k]
        return RetrievalResult(
            items=items,
            retriever_version=self.version,
            total_candidates=len(filtered),
            no_match=len(items) == 0,
            embedding_evidence=evidence,
        )


def _l2_normalize(vector: Sequence[float]) -> tuple[float, ...]:
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0.0:
        return tuple(0.0 for _ in vector)
    return tuple(value / norm for value in vector)


def _cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    return float(sum(a * b for a, b in zip(left, right, strict=True)))


@dataclass
class InMemoryFixedVectorStore:
    """In-process exact cosine search over fixture vectors (CI / evaluation)."""

    records: dict[str, tuple[tuple[float, ...], Chunk]] = field(
        default_factory=lambda: {}
    )
    knowledge_base_id: str = "default"
    index_version_id: str = "fixed-index"
    active: bool = True

    def upsert_embeddings(self, records: Sequence[object]) -> None:
        del records
        raise NotImplementedError(
            "InMemoryFixedVectorStore is read-only; load fixtures instead"
        )

    def search(self, request: VectorSearchRequest) -> tuple[RetrievedChunk, ...]:
        if request.top_k <= 0:
            return ()
        if request.knowledge_base_id != self.knowledge_base_id:
            return ()
        if request.index_version_id != self.index_version_id:
            return ()
        if request.active_only and not self.active:
            return ()

        query = _l2_normalize(request.query_vector)
        scored: list[RetrievedChunk] = []
        for _chunk_id, (vector, chunk) in self.records.items():
            if request.document_ids and chunk.document_id not in request.document_ids:
                continue
            similarity = _cosine_similarity(query, vector)
            scored.append(RetrievedChunk(chunk=chunk, score=float(similarity)))

        scored.sort(
            key=lambda item: (-item.score, item.chunk.position, item.chunk.chunk_id)
        )
        limit = max(request.top_k, request.candidate_k)
        candidates = scored[:limit]
        return tuple(candidates[: request.top_k])


@dataclass(frozen=True, slots=True)
class FixedEmbeddingTable:
    """Lookup table for fixed evaluation vectors (not a semantic model)."""

    dimensions: int
    model_key: str
    embedding_version: str
    chunk_vectors: Mapping[str, tuple[float, ...]]
    query_vectors: Mapping[str, tuple[float, ...]]

    def embed_query(self, text: str) -> list[float]:
        vector = self.query_vectors.get(text)
        if vector is None:
            raise KeyError(f"no fixed query vector for question: {text!r}")
        if len(vector) != self.dimensions:
            raise ValueError(
                f"query vector dimensions mismatch: expected {self.dimensions}, "
                f"got {len(vector)}"
            )
        return list(vector)

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        del texts
        raise NotImplementedError(
            "FixedEmbeddingTable does not embed arbitrary documents; "
            "use chunk_vectors from the fixture"
        )


def load_fixed_embedding_fixture(path: Path) -> FixedEmbeddingTable:
    """Load ``fixtures/evaluation/embeddings.json`` (fail fast if unusable)."""

    if not path.is_file():
        raise FileNotFoundError(f"fixed embedding fixture missing: {path}")
    loaded: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"fixed embedding fixture must be an object: {path}")
    payload = cast(dict[str, Any], loaded)

    dimensions = int(payload["dimensions"])
    model_key = str(payload["model_key"])
    embedding_version = str(payload["embedding_version"])
    raw_vectors_obj = payload.get("vectors")
    if not isinstance(raw_vectors_obj, dict) or not raw_vectors_obj:
        raise ValueError(
            f"fixed embedding fixture has empty or missing vectors: {path}"
        )
    raw_vectors = cast(dict[str, Any], raw_vectors_obj)
    raw_queries_obj = payload.get("queries")
    if not isinstance(raw_queries_obj, dict) or not raw_queries_obj:
        raise ValueError(
            f"fixed embedding fixture has empty or missing queries: {path}"
        )
    raw_queries = cast(dict[str, Any], raw_queries_obj)

    chunk_vectors: dict[str, tuple[float, ...]] = {}
    for chunk_id, values_obj in raw_vectors.items():
        if not isinstance(values_obj, list):
            raise ValueError(
                f"invalid vector for {chunk_id!r}: expected {dimensions} floats"
            )
        values = cast(list[Any], values_obj)
        if len(values) != dimensions:
            raise ValueError(
                f"invalid vector for {chunk_id!r}: expected {dimensions} floats"
            )
        chunk_vectors[str(chunk_id)] = _l2_normalize(
            tuple(float(value) for value in values)
        )

    query_vectors: dict[str, tuple[float, ...]] = {}
    for question, values_obj in raw_queries.items():
        if not isinstance(values_obj, list):
            raise ValueError(
                f"invalid query vector for {question!r}: expected {dimensions} floats"
            )
        values = cast(list[Any], values_obj)
        if len(values) != dimensions:
            raise ValueError(
                f"invalid query vector for {question!r}: expected {dimensions} floats"
            )
        query_vectors[str(question)] = _l2_normalize(
            tuple(float(value) for value in values)
        )

    return FixedEmbeddingTable(
        dimensions=dimensions,
        model_key=model_key,
        embedding_version=embedding_version,
        chunk_vectors=chunk_vectors,
        query_vectors=query_vectors,
    )


def build_fixed_vector_store(
    chunks: Sequence[Chunk],
    table: FixedEmbeddingTable,
    *,
    knowledge_base_id: str = "default",
    index_version_id: str = "fixed-index",
) -> InMemoryFixedVectorStore:
    """Attach fixture vectors to in-memory chunks; fail if any chunk is missing."""

    records: dict[str, tuple[tuple[float, ...], Chunk]] = {}
    missing: list[str] = []
    for chunk in chunks:
        vector = table.chunk_vectors.get(chunk.chunk_id)
        if vector is None:
            missing.append(chunk.chunk_id)
            continue
        records[chunk.chunk_id] = (vector, chunk)
    if missing:
        raise ValueError(
            "fixed embedding fixture missing vectors for chunks: "
            + ", ".join(sorted(missing))
        )
    return InMemoryFixedVectorStore(
        records=records,
        knowledge_base_id=knowledge_base_id,
        index_version_id=index_version_id,
        active=True,
    )
