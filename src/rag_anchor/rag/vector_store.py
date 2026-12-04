"""Exact nearest-neighbor vector store backed by PostgreSQL + pgvector."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import (
    ColumnElement,
    String,
    and_,
    any_,
    bindparam,
    cast,
    func,
    literal,
    select,
)
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.orm import Session

from rag_anchor.db.models import (
    Chunk,
    ChunkEmbedding,
    Document,
    DocumentRevision,
    IndexVersion,
    KnowledgeBase,
)
from rag_anchor.rag.models import Chunk as DomainChunk
from rag_anchor.rag.models import RetrievedChunk


@dataclass(frozen=True, slots=True)
class EmbeddingRecord:
    """A vector to persist for one chunk inside an index version."""

    chunk_id: str
    index_version_id: str
    embedding_version: str
    model_key: str
    dimensions: int
    vector: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class VectorSearchRequest:
    """Exact vector search request scoped to one knowledge base index."""

    query_vector: tuple[float, ...]
    knowledge_base_id: str
    index_version_id: str
    top_k: int
    candidate_k: int
    document_ids: tuple[str, ...] = ()
    active_only: bool = True


class VectorStore(Protocol):
    """Persistence and search boundary for chunk embeddings."""

    def upsert_embeddings(self, records: Sequence[EmbeddingRecord]) -> None: ...

    def search(self, request: VectorSearchRequest) -> tuple[RetrievedChunk, ...]: ...


class PgVectorStore:
    """Exact cosine-distance search using pgvector (no HNSW)."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def upsert_embeddings(self, records: Sequence[EmbeddingRecord]) -> None:
        for record in records:
            if len(record.vector) != record.dimensions:
                raise ValueError(
                    "embedding dimensions do not match vector length: "
                    f"{record.dimensions} != {len(record.vector)}"
                )
            existing = self._session.scalar(
                select(ChunkEmbedding).where(
                    ChunkEmbedding.index_version_id == record.index_version_id,
                    ChunkEmbedding.chunk_id == record.chunk_id,
                )
            )
            vector = list(record.vector)
            if existing is None:
                self._session.add(
                    ChunkEmbedding(
                        id=str(uuid.uuid4()),
                        chunk_id=record.chunk_id,
                        index_version_id=record.index_version_id,
                        embedding_version=record.embedding_version,
                        model_key=record.model_key,
                        dimensions=record.dimensions,
                        vector=vector,
                    )
                )
            else:
                existing.embedding_version = record.embedding_version
                existing.model_key = record.model_key
                existing.dimensions = record.dimensions
                existing.vector = vector
        self._session.flush()

    def copy_compatible_embeddings(
        self,
        *,
        source_index_version_id: str,
        target_index_version_id: str,
        chunk_ids: Sequence[str],
        embedding_version: str,
        model_key: str,
        dimensions: int,
    ) -> int:
        rows = select(
            cast(func.gen_random_uuid(), String),
            ChunkEmbedding.chunk_id,
            literal(target_index_version_id),
            ChunkEmbedding.embedding_version,
            ChunkEmbedding.model_key,
            ChunkEmbedding.dimensions,
            ChunkEmbedding.vector,
        ).where(
            ChunkEmbedding.index_version_id == source_index_version_id,
            ChunkEmbedding.chunk_id
            == any_(bindparam("chunk_ids", value=list(chunk_ids), type_=ARRAY(String))),
            ChunkEmbedding.embedding_version == embedding_version,
            ChunkEmbedding.model_key == model_key,
            ChunkEmbedding.dimensions == dimensions,
            func.vector_dims(ChunkEmbedding.vector) == dimensions,
        )
        copy = (
            insert(ChunkEmbedding)
            .from_select(
                (
                    "id",
                    "chunk_id",
                    "index_version_id",
                    "embedding_version",
                    "model_key",
                    "dimensions",
                    "vector",
                ),
                rows,
            )
            .returning(ChunkEmbedding.chunk_id)
        )
        return len(self._session.scalars(copy).all())

    def search(self, request: VectorSearchRequest) -> tuple[RetrievedChunk, ...]:
        if request.top_k <= 0:
            return ()

        index_version = self._session.get(IndexVersion, request.index_version_id)
        if index_version is None:
            return ()
        if index_version.knowledge_base_id != request.knowledge_base_id:
            return ()
        if request.active_only and index_version.status in {"building", "failed"}:
            return ()
        if request.active_only and index_version.status != "active":
            return ()

        knowledge_base = self._session.get(KnowledgeBase, request.knowledge_base_id)
        if knowledge_base is None:
            return ()
        if (
            request.active_only
            and knowledge_base.active_index_version_id != request.index_version_id
        ):
            return ()

        distance = ChunkEmbedding.vector.cosine_distance(list(request.query_vector))
        limit = max(request.top_k, request.candidate_k)
        filters: list[ColumnElement[bool]] = [
            ChunkEmbedding.index_version_id == request.index_version_id,
            Document.knowledge_base_id == request.knowledge_base_id,
            ChunkEmbedding.embedding_version == index_version.embedding_version,
            ChunkEmbedding.model_key == index_version.model_key,
            ChunkEmbedding.dimensions == len(request.query_vector),
        ]
        if request.active_only:
            filters.extend(
                [
                    Document.active_revision_id == DocumentRevision.id,
                    DocumentRevision.status == "active",
                    IndexVersion.status == "active",
                    KnowledgeBase.active_index_version_id == request.index_version_id,
                ]
            )
        if request.document_ids:
            filters.append(Document.id.in_(request.document_ids))

        stmt = (
            select(Chunk, Document, DocumentRevision, distance.label("distance"))
            .join(ChunkEmbedding, ChunkEmbedding.chunk_id == Chunk.id)
            .join(DocumentRevision, DocumentRevision.id == Chunk.revision_id)
            .join(Document, Document.id == DocumentRevision.document_id)
            .join(IndexVersion, IndexVersion.id == ChunkEmbedding.index_version_id)
            .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
            .where(and_(*filters))
            .order_by(distance, Chunk.position, Chunk.id)
            .limit(limit)
        )

        rows = self._session.execute(stmt).all()
        results: list[RetrievedChunk] = []
        for row in rows[: request.top_k]:
            chunk = row[0]
            document = row[1]
            revision = row[2]
            distance_value = float(row[3])
            similarity = 1.0 - distance_value
            results.append(
                RetrievedChunk(
                    chunk=DomainChunk(
                        chunk_id=chunk.id,
                        document_id=document.id,
                        title=document.title,
                        source_url=document.source_url,
                        text=chunk.text,
                        position=chunk.position,
                        revision_id=revision.id,
                    ),
                    score=float(similarity),
                )
            )
        return tuple(results)
