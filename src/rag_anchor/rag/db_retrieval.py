"""Database-backed hybrid retrieval over PostgreSQL + pgvector."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.api.exceptions import DatabaseUnavailableError
from rag_anchor.config import Settings, get_settings
from rag_anchor.db.models import ChunkEmbedding, Document, DocumentRevision
from rag_anchor.db.repositories import SqlAlchemyDocumentRepository
from rag_anchor.embeddings.provider import (
    EmbeddingProvider,
    EmbeddingProviderError,
    assert_provider_matches_index,
    build_embedding_provider,
)
from rag_anchor.rag.hybrid_retrieval import HybridRetriever
from rag_anchor.rag.keyword_retrieval import KeywordRetriever
from rag_anchor.rag.models import Chunk as DomainChunk
from rag_anchor.rag.readiness import ensure_queryable
from rag_anchor.rag.retrieval_models import RetrievalRequest, RetrievalResult
from rag_anchor.rag.vector_retrieval import VectorRetriever
from rag_anchor.rag.vector_store import PgVectorStore


def load_active_domain_chunks(
    session: Session, knowledge_base_id: str
) -> tuple[DomainChunk, ...]:
    """Load chunks from each document's active revision within one knowledge base."""

    repository = SqlAlchemyDocumentRepository(session)
    documents = session.scalars(
        select(Document).where(Document.knowledge_base_id == knowledge_base_id)
    ).all()
    chunks: list[DomainChunk] = []
    for document in documents:
        if document.active_revision_id is None:
            continue
        revision = session.get(DocumentRevision, document.active_revision_id)
        if revision is None or revision.status != "active":
            continue
        for record in repository.list_chunks(revision.id):
            chunks.append(
                DomainChunk(
                    chunk_id=record.id,
                    document_id=document.id,
                    title=document.title,
                    source_url=document.source_url,
                    text=record.text,
                    position=record.position,
                    revision_id=revision.id,
                )
            )
    return tuple(chunks)


@dataclass(slots=True)
class PgHybridRetriever:
    """Resolve the active index, then fuse pgvector + keyword retrieval.

    Opens a short-lived SQLAlchemy session per ``retrieve`` call so the default
    ASGI app never answers from in-memory fixtures.
    """

    session_factory: sessionmaker[Session]
    settings: Settings
    embedding_provider: EmbeddingProvider | None = None
    last_retriever_version: str | None = None
    last_embedding_version: str | None = None

    def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        settings = self.settings
        knowledge_base_id = (
            request.knowledge_base_id or settings.default_knowledge_base_id
        )
        try:
            session = self.session_factory()
        except Exception as exc:  # noqa: BLE001
            raise DatabaseUnavailableError("database connection failed") from exc

        try:
            _knowledge_base, index_version = ensure_queryable(
                session, knowledge_base_id=knowledge_base_id
            )
            provider = self.embedding_provider or build_embedding_provider(settings)
            embedding_dim = session.scalar(
                select(ChunkEmbedding.dimensions)
                .where(ChunkEmbedding.index_version_id == index_version.id)
                .limit(1)
            )
            assert_provider_matches_index(
                provider=provider,
                index_model_key=index_version.model_key,
                index_embedding_version=index_version.embedding_version,
                index_dimensions=(
                    int(embedding_dim) if embedding_dim is not None else None
                ),
            )
            try:
                vector = VectorRetriever(
                    vector_store=PgVectorStore(session),
                    embedder=provider,
                    knowledge_base_id=knowledge_base_id,
                    index_version_id=index_version.id,
                )
                keyword = KeywordRetriever(
                    load_active_domain_chunks(session, knowledge_base_id)
                )
                hybrid = HybridRetriever(
                    vector_retriever=vector, keyword_retriever=keyword
                )
                scoped = RetrievalRequest(
                    question=request.question,
                    knowledge_base_id=knowledge_base_id,
                    top_k=request.top_k,
                    candidate_k=request.candidate_k,
                    document_ids=request.document_ids,
                    active_only=request.active_only,
                )
                result = hybrid.retrieve(scoped)
            except EmbeddingProviderError:
                raise
            except DatabaseUnavailableError:
                raise
            except SQLAlchemyError as exc:
                raise DatabaseUnavailableError("database query failed") from exc
            except Exception as exc:  # noqa: BLE001 - treat unexpected DB errors
                message = str(exc).lower()
                if "connection" in message or "operational" in message:
                    raise DatabaseUnavailableError(
                        "database connection failed"
                    ) from exc
                raise
            self.last_retriever_version = result.retriever_version
            self.last_embedding_version = (
                index_version.embedding_version or provider.embedding_version
            )
            return result
        finally:
            session.close()


def build_default_pg_retriever(
    *,
    settings: Settings | None = None,
    session_factory: sessionmaker[Session] | None = None,
    embedding_provider: EmbeddingProvider | None = None,
) -> PgHybridRetriever:
    """Build the production/default retriever wired to PostgreSQL + pgvector."""

    from rag_anchor.db.session import create_engine, create_session_factory

    resolved = settings or get_settings()
    factory = session_factory or create_session_factory(
        engine=create_engine(resolved), settings=resolved
    )
    return PgHybridRetriever(
        session_factory=factory,
        settings=resolved,
        embedding_provider=embedding_provider,
    )
