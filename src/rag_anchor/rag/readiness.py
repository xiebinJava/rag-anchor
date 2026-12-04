"""Lightweight readiness checks for /ready (no vector search)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import Engine, Select, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.api.exceptions import (
    DatabaseUnavailableError,
    DocumentImportError,
    IndexNotReadyError,
    IndexUnavailableError,
    ResourceNotFoundError,
)
from rag_anchor.config import Settings, get_settings
from rag_anchor.db.models import (
    Chunk,
    ChunkEmbedding,
    Document,
    DocumentRetirement,
    DocumentRevision,
    IndexVersion,
    KnowledgeBase,
)

ReadyStatus = Literal["ok", "degraded", "not_ready"]


@dataclass(frozen=True, slots=True)
class ReadyCheckResult:
    """Outcome of a readiness probe."""

    http_status: int
    code: int
    msg: str
    status: ReadyStatus
    detail: str | None = None


@dataclass
class _CacheEntry:
    expires_at: float
    result: ReadyCheckResult


_ready_cache: dict[str, _CacheEntry] = {}


def clear_ready_cache() -> None:
    """Drop cached readiness results (tests / forced refresh)."""

    _ready_cache.clear()


def _active_snapshot_chunk_ids(
    session: Session, knowledge_base: KnowledgeBase
) -> set[str]:
    """Return chunk ids belonging to the KB's currently active revisions."""

    rows = session.scalars(
        select(Chunk.id)
        .join(DocumentRevision, Chunk.revision_id == DocumentRevision.id)
        .join(Document, DocumentRevision.document_id == Document.id)
        .where(
            Document.knowledge_base_id == knowledge_base.id,
            Document.active_revision_id == DocumentRevision.id,
            DocumentRevision.status == "active",
        )
    ).all()
    return {str(chunk_id) for chunk_id in rows}


def _active_snapshot_revision_ids(
    session: Session, knowledge_base: KnowledgeBase
) -> set[str]:
    """Return active revision ids that should be represented by an index."""

    rows = session.scalars(
        select(DocumentRevision.id)
        .join(Document, DocumentRevision.document_id == Document.id)
        .where(
            Document.knowledge_base_id == knowledge_base.id,
            Document.active_revision_id == DocumentRevision.id,
            DocumentRevision.status == "active",
        )
    ).all()
    return {str(revision_id) for revision_id in rows}


def _active_index(session: Session, knowledge_base: KnowledgeBase) -> IndexVersion:
    index_id = knowledge_base.active_index_version_id
    if not index_id:
        raise IndexNotReadyError("knowledge base has no active index")

    index_version = session.get(IndexVersion, index_id)
    if index_version is None:
        raise IndexUnavailableError("active index version row is missing")
    if index_version.knowledge_base_id != knowledge_base.id:
        raise IndexUnavailableError("active index belongs to another knowledge base")
    if index_version.status != "active":
        raise IndexUnavailableError(
            f"active index status is {index_version.status!r}, expected 'active'"
        )

    return index_version


def _integrity_ok(
    session: Session, knowledge_base: KnowledgeBase, index_version: IndexVersion
) -> None:
    index_id = index_version.id
    embedding_count = session.scalar(
        select(func.count())
        .select_from(ChunkEmbedding)
        .where(ChunkEmbedding.index_version_id == index_id)
    )
    if embedding_count is None or int(embedding_count) <= 0:
        if not _active_snapshot_revision_ids(session, knowledge_base):
            # A published empty index is a valid terminal state after a
            # complete sweep removes every document from the knowledge base.
            return
        raise IndexUnavailableError("active index has no embeddings")

    distinct_dimensions = session.scalars(
        select(ChunkEmbedding.dimensions)
        .where(ChunkEmbedding.index_version_id == index_id)
        .distinct()
    ).all()
    if len(distinct_dimensions) != 1:
        raise IndexUnavailableError(
            "active index embedding dimensions are inconsistent"
        )

    mismatched = session.scalar(
        select(func.count())
        .select_from(ChunkEmbedding)
        .where(
            ChunkEmbedding.index_version_id == index_id,
            (
                (ChunkEmbedding.embedding_version != index_version.embedding_version)
                | (ChunkEmbedding.model_key != index_version.model_key)
            ),
        )
    )
    if mismatched:
        raise IndexUnavailableError(
            "active index embedding metadata does not match index version"
        )

    snapshot_chunk_ids = _active_snapshot_chunk_ids(session, knowledge_base)
    if snapshot_chunk_ids:
        embedded_chunk_ids = {
            str(chunk_id)
            for chunk_id in session.scalars(
                select(ChunkEmbedding.chunk_id).where(
                    ChunkEmbedding.index_version_id == index_id
                )
            ).all()
        }
        missing = snapshot_chunk_ids - embedded_chunk_ids
        if missing:
            raise IndexUnavailableError(
                "active index is missing embeddings for some snapshot chunks"
            )


def probe_readiness(
    session: Session,
    *,
    knowledge_base_id: str,
) -> ReadyCheckResult:
    """Run a cheap readiness probe against an open session."""

    knowledge_base = session.get(KnowledgeBase, knowledge_base_id)
    if knowledge_base is None:
        raise ResourceNotFoundError(f"knowledge base not found: {knowledge_base_id}")
    if knowledge_base.status != "active":
        raise IndexNotReadyError("knowledge base is inactive")
    if not knowledge_base.active_index_version_id:
        # /ready maps "no active index" to HTTP 503 + business code 40901.
        # /api/v1/query keeps HTTP 409 + 40901 via IndexNotReadyError.
        return ReadyCheckResult(
            http_status=503,
            code=40901,
            msg="index_not_ready",
            status="not_ready",
            detail="no active index",
        )
    try:
        _integrity_ok(session, knowledge_base, _active_index(session, knowledge_base))
    except IndexNotReadyError:
        return ReadyCheckResult(
            http_status=503,
            code=40901,
            msg="index_not_ready",
            status="not_ready",
            detail="no active index",
        )
    except IndexUnavailableError as exc:
        return ReadyCheckResult(
            http_status=503,
            code=50302,
            msg="index_unavailable",
            status="degraded",
            detail=str(exc),
        )
    return ReadyCheckResult(
        http_status=200,
        code=10000,
        msg="success",
        status="ok",
    )


def check_readiness(
    session_factory: sessionmaker[Session],
    *,
    settings: Settings | None = None,
    use_cache: bool = True,
) -> ReadyCheckResult:
    """Check whether the default knowledge base can serve queries."""

    resolved = settings or get_settings()
    cache_key = resolved.default_knowledge_base_id
    now = time.monotonic()
    if use_cache:
        cached = _ready_cache.get(cache_key)
        if cached is not None and cached.expires_at > now:
            return cached.result

    try:
        session = session_factory()
    except Exception:  # noqa: BLE001 - map any connect failure
        result = ReadyCheckResult(
            http_status=503,
            code=50301,
            msg="database_unavailable",
            status="degraded",
            detail="database connection failed",
        )
        _store_cache(cache_key, result, resolved.ready_check_ttl_seconds, now)
        return result

    try:
        try:
            session.execute(text("SELECT 1"))
        except Exception:  # noqa: BLE001
            result = ReadyCheckResult(
                http_status=503,
                code=50301,
                msg="database_unavailable",
                status="degraded",
                detail="database connection failed",
            )
            _store_cache(cache_key, result, resolved.ready_check_ttl_seconds, now)
            return result

        try:
            result = probe_readiness(
                session, knowledge_base_id=resolved.default_knowledge_base_id
            )
        except ResourceNotFoundError:
            result = ReadyCheckResult(
                http_status=404,
                code=40401,
                msg="resource_not_found",
                status="not_ready",
                detail="knowledge base not found",
            )
        except SQLAlchemyError:
            result = ReadyCheckResult(
                http_status=503,
                code=50301,
                msg="database_unavailable",
                status="degraded",
                detail="database query failed",
            )
        _store_cache(cache_key, result, resolved.ready_check_ttl_seconds, now)
        return result
    finally:
        session.close()


def _store_cache(
    key: str, result: ReadyCheckResult, ttl_seconds: float, now: float
) -> None:
    if ttl_seconds <= 0:
        return
    _ready_cache[key] = _CacheEntry(expires_at=now + ttl_seconds, result=result)


def published_document_ids(kb_id: str, index_id: str) -> Select[str]:
    """Document identities eligible for scoped retrieval on this active index."""
    return (
        select(Document.id)
        .join(DocumentRevision, DocumentRevision.id == Document.active_revision_id)
        .join(Chunk, Chunk.revision_id == DocumentRevision.id)
        .join(ChunkEmbedding, ChunkEmbedding.chunk_id == Chunk.id)
        .where(
            Document.knowledge_base_id == kb_id,
            DocumentRevision.document_id == Document.id,
            DocumentRevision.status == "active",
            ChunkEmbedding.index_version_id == index_id,
            ~select(DocumentRetirement.document_id)
            .where(DocumentRetirement.document_id == Document.id)
            .exists(),
        )
        .distinct()
    )


def _require_document_scope(
    session: Session, kb_id: str, index_id: str, document_ids: tuple[str, ...]
) -> None:
    requested = set(document_ids)
    published = set(
        session.scalars(
            published_document_ids(kb_id, index_id).where(Document.id.in_(requested))
        )
    )
    if published != requested:
        raise DocumentImportError("document_scope_unavailable", 409)


def ensure_queryable(
    session: Session,
    *,
    knowledge_base_id: str,
    document_ids: tuple[str, ...] = (),
    expected_index_id: str | None = None,
) -> tuple[KnowledgeBase, IndexVersion]:
    """Validate KB + active index for a query; raise typed errors on failure."""

    try:
        session.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001
        raise DatabaseUnavailableError("database connection failed") from exc

    try:
        knowledge_base = session.get(KnowledgeBase, knowledge_base_id)
        if knowledge_base is None:
            raise ResourceNotFoundError(
                f"knowledge base not found: {knowledge_base_id}"
            )
        if knowledge_base.status != "active":
            raise IndexNotReadyError("knowledge base is inactive")
        index_version = _active_index(session, knowledge_base)
        if expected_index_id is not None and index_version.id != expected_index_id:
            raise IndexUnavailableError("index changed during scoped query")
        if document_ids:
            _require_document_scope(
                session, knowledge_base_id, index_version.id, document_ids
            )
        _integrity_ok(session, knowledge_base, index_version)
        return knowledge_base, index_version
    except (
        DatabaseUnavailableError,
        IndexNotReadyError,
        IndexUnavailableError,
        ResourceNotFoundError,
    ):
        raise
    except SQLAlchemyError as exc:
        raise DatabaseUnavailableError("database query failed") from exc


def engine_reachable(engine: Engine) -> bool:
    """Return True when a trivial round-trip against the engine succeeds."""

    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except Exception:  # noqa: BLE001
        return False
