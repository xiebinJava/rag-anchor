"""Database-backed hybrid retrieval over PostgreSQL + pgvector."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.api.exceptions import (
    DatabaseUnavailableError,
    DocumentImportError,
    IndexUnavailableError,
)
from rag_anchor.config import Settings, get_settings
from rag_anchor.db.models import (
    Chunk,
    ChunkEmbedding,
    Document,
    DocumentRevision,
    KnowledgeBase,
)
from rag_anchor.db.repositories import SqlAlchemyDocumentRepository
from rag_anchor.embeddings.provider import (
    EmbeddingProvider,
    EmbeddingProviderError,
    ObservedQueryBatchEmbedder,
    assert_provider_matches_index,
    build_embedding_provider,
    validate_embedding_batch,
)
from rag_anchor.providers.identity import ModelEvidence, evidence_coverage
from rag_anchor.rag.automatic_subqueries import AUTOMATIC_SUBQUERY_VERSION
from rag_anchor.rag.hybrid_retrieval import HybridRetriever
from rag_anchor.rag.keyword_retrieval import KeywordRetriever
from rag_anchor.rag.models import Chunk as DomainChunk
from rag_anchor.rag.readiness import ensure_queryable
from rag_anchor.rag.retrieval_models import RetrievalRequest, RetrievalResult
from rag_anchor.rag.subqueries import merge_subquery_results, split_explicit_questions
from rag_anchor.rag.vector_retrieval import QueryEmbedder, VectorRetriever
from rag_anchor.rag.vector_store import PgVectorStore
from rag_anchor.sources.cloud_access import require_retrieval_scope


def load_active_domain_chunks(
    session: Session, knowledge_base_id: str, document_ids: tuple[str, ...] = ()
) -> tuple[DomainChunk, ...]:
    """Load chunks from each document's active revision within one knowledge base."""

    repository = SqlAlchemyDocumentRepository(session)
    statement = select(Document).where(Document.knowledge_base_id == knowledge_base_id)
    if document_ids:
        statement = statement.where(Document.id.in_(document_ids))
    documents = session.scalars(statement).all()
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


@dataclass(frozen=True, slots=True)
class _PreparedQueryEmbeddings:
    dimensions: int
    by_question: dict[str, list[float]]
    observation: ModelEvidence | None

    def embed_query(self, text: str) -> list[float]:
        return self.by_question[text]

    def embed_query_observed(
        self, text: str
    ) -> tuple[list[float], ModelEvidence | None]:
        return self.embed_query(text), self.observation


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

    def retrieve(
        self,
        request: RetrievalRequest,
        *,
        check_snapshot: Callable[[Session], str] | None = None,
    ) -> RetrievalResult:
        settings = self.settings
        knowledge_base_id = (
            request.knowledge_base_id or settings.default_knowledge_base_id
        )
        try:
            session = self.session_factory()
        except Exception as exc:  # noqa: BLE001
            raise DatabaseUnavailableError("database connection failed") from exc

        try:
            # Check the audience in the same snapshot used for both retrieval arms.
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            scope = require_retrieval_scope(session, settings, knowledge_base_id)
            _knowledge_base, index_version = ensure_queryable(
                session,
                knowledge_base_id=knowledge_base_id,
                document_ids=request.document_ids,
            )
            automatic = request.automatic_retrieval
            if automatic is not None:
                if scope is not None:
                    raise DocumentImportError("source_access_revoked", 403)
                if index_version.id != automatic.index_id:
                    raise IndexUnavailableError("automatic pilot index changed")
            digest = check_snapshot(session) if check_snapshot is not None else None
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
            parts = (
                split_explicit_questions(request.question)
                if request.subquery_pilot
                and knowledge_base_id in settings.query_subquery_pilot_kb_ids
                and scope is None
                and embedding_dim is not None
                else ()
            )
            if automatic is not None and embedding_dim is not None:
                parts = automatic.queries
            try:
                query_embedder: QueryEmbedder = provider
                if parts and isinstance(provider, ObservedQueryBatchEmbedder):
                    questions = (request.question, *parts)
                    batch = provider.embed_queries_observed(questions)
                    if batch is not None:
                        validate_embedding_batch(
                            batch.vectors,
                            expected_count=len(questions),
                            dimensions=provider.dimensions,
                        )
                        observation = evidence_coverage(batch.evidence)
                        if observation.status == "conflict":
                            raise EmbeddingProviderError(
                                "conflicting query batch model"
                            )
                        query_embedder = _PreparedQueryEmbeddings(
                            provider.dimensions,
                            dict(zip(questions, batch.vectors, strict=True)),
                            observation.identity,
                        )
                vector = VectorRetriever(
                    vector_store=PgVectorStore(session),
                    embedder=query_embedder,
                    knowledge_base_id=knowledge_base_id,
                    index_version_id=index_version.id,
                )
                keyword = KeywordRetriever(
                    load_active_domain_chunks(
                        session, knowledge_base_id, request.document_ids
                    )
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
                if isinstance(query_embedder, _PreparedQueryEmbeddings):
                    auxiliary = [
                        hybrid.retrieve(replace(scoped, question=part))
                        for part in parts
                    ]
                    result = merge_subquery_results(
                        result,
                        auxiliary,
                        scoped.top_k,
                        prioritize_subquestions=(
                            automatic is not None
                            or knowledge_base_id in settings.query_subquery_top5_kb_ids
                        ),
                        reserve_distinct_evidence=automatic is not None,
                    )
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
            if automatic is not None:
                result = replace(
                    result,
                    retriever_version=f"{result.retriever_version}+{AUTOMATIC_SUBQUERY_VERSION}",
                )
            self.last_retriever_version = result.retriever_version
            self.last_embedding_version = (
                index_version.embedding_version or provider.embedding_version
            )
            return replace(result, index_id=index_version.id, snapshot_digest=digest)
        except SQLAlchemyError as exc:
            raise DatabaseUnavailableError("database query failed") from exc
        finally:
            session.close()

    def confirm_document_scope(
        self, kb_id: str, index_id: str, document_ids: tuple[str, ...]
    ) -> None:
        with self.session_factory() as session:
            try:
                session.connection(
                    execution_options={"isolation_level": "REPEATABLE READ"}
                )
                require_retrieval_scope(session, self.settings, kb_id)
                ensure_queryable(
                    session,
                    knowledge_base_id=kb_id,
                    document_ids=document_ids,
                    expected_index_id=index_id,
                )
            except SQLAlchemyError as exc:
                raise DatabaseUnavailableError("database query failed") from exc

    def confirm_pilot_snapshot(
        self,
        kb_id: str,
        index_id: str,
        chunk_ids: tuple[str, ...],
        *,
        check_policy: Callable[[Session, KnowledgeBase], None] | None = None,
    ) -> None:
        """Fence pilot evidence against concurrent publication or access changes."""
        try:
            with self.session_factory() as session:
                session.connection(
                    execution_options={"isolation_level": "REPEATABLE READ"}
                )
                if require_retrieval_scope(session, self.settings, kb_id) is not None:
                    raise DocumentImportError("source_access_revoked", 403)
                library, current = ensure_queryable(session, knowledge_base_id=kb_id)
                if current.id != index_id:
                    raise IndexUnavailableError(
                        "query index changed during pilot request"
                    )
                if check_policy is not None:
                    check_policy(session, library)
                if chunk_ids:
                    active_ids = set(
                        session.scalars(
                            select(Chunk.id)
                            .join(
                                DocumentRevision,
                                DocumentRevision.id == Chunk.revision_id,
                            )
                            .join(Document, Document.id == DocumentRevision.document_id)
                            .where(
                                Chunk.id.in_(chunk_ids),
                                Document.knowledge_base_id == kb_id,
                                Document.active_revision_id == DocumentRevision.id,
                                DocumentRevision.status == "active",
                            )
                        )
                    )
                    if active_ids != set(chunk_ids):
                        raise IndexUnavailableError(
                            "pilot evidence is no longer active"
                        )
        except SQLAlchemyError as exc:
            raise DatabaseUnavailableError("database query failed") from exc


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
