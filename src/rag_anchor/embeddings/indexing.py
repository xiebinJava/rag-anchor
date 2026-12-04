"""Knowledge-base snapshot indexing and atomic publish."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from rag_anchor import __version__
from rag_anchor.config import Settings, get_settings
from rag_anchor.db.bootstrap import ensure_default_knowledge_base
from rag_anchor.db.models import IndexVersion, KnowledgeBase
from rag_anchor.db.repositories import (
    DocumentRepository,
    RevisionRecord,
    SqlAlchemyDocumentRepository,
)
from rag_anchor.db.repositories import (
    StaleIndexSnapshotError as RepositoryStaleIndexSnapshotError,
)
from rag_anchor.embeddings.models import IndexResult
from rag_anchor.embeddings.provider import (
    EmbeddingProvider,
    EmbeddingProviderError,
    build_embedding_provider,
    validate_embedding_batch,
)
from rag_anchor.observability.trace import log_extra
from rag_anchor.rag.vector_store import EmbeddingRecord, PgVectorStore, VectorStore

_DEFAULT_BATCH_SIZE = 32

logger = logging.getLogger("rag_anchor.embeddings.indexing")


class IndexingService(Protocol):
    """Build a complete knowledge-base embedding snapshot and publish it."""

    def build_index(
        self,
        knowledge_base_id: str,
        *,
        progress_callback: Callable[[], None] | None = None,
    ) -> IndexResult: ...


class IndexingError(RuntimeError):
    """Raised when snapshot validation or publish fails."""


class StaleIndexSnapshotError(IndexingError):
    """Raised when a newer build already published for the knowledge base."""


@dataclass(slots=True)
class DefaultIndexingService:
    """Build embeddings for a KB snapshot and publish only after validation.

    Snapshot selection uses ``DocumentRepository.list_snapshot_revisions``:
    newest ``ready`` revision per document, else the current ``active``
    revision. Every rebuild creates a NEW ``index_versions`` row even when the
    provider is unchanged. Failure marks the new index version and only the
    newly staged ``ready`` revisions selected for this build as ``failed``;
    prior actives stay untouched. The ``building`` row and failure markers are
    committed on an independent session/connection so they survive the caller's
    ``session_scope`` rollback without committing unrelated caller work.
    """

    repository: DocumentRepository
    vector_store: VectorStore
    provider: EmbeddingProvider
    session: Session
    chunk_config_hash: str
    batch_size: int = _DEFAULT_BATCH_SIZE
    provider_kind: str = "fake"

    @classmethod
    def create(
        cls,
        session: Session,
        *,
        settings: Settings | None = None,
        provider: EmbeddingProvider | None = None,
        batch_size: int = _DEFAULT_BATCH_SIZE,
    ) -> DefaultIndexingService:
        resolved = settings or get_settings()
        return cls(
            repository=SqlAlchemyDocumentRepository(session),
            vector_store=PgVectorStore(session),
            provider=provider or build_embedding_provider(resolved),
            session=session,
            chunk_config_hash=resolved.chunk_config().stable_hash(),
            batch_size=batch_size,
            provider_kind=resolved.embedding_provider,
        )

    def build_index(
        self,
        knowledge_base_id: str,
        *,
        progress_callback: Callable[[], None] | None = None,
    ) -> IndexResult:
        started_mono = time.perf_counter()
        ensure_default_knowledge_base(self.session)
        knowledge_base = self.session.get(KnowledgeBase, knowledge_base_id)
        if knowledge_base is None:
            raise IndexingError(f"knowledge base not found: {knowledge_base_id}")
        expected_active_index_version_id = knowledge_base.active_index_version_id

        snapshot = self.repository.list_snapshot_revisions(knowledge_base_id)
        # Complete empty snapshot (empty source / all docs deactivated) must
        # still publish so the prior active index cannot keep serving deleted
        # content. Do not fail the Job with IndexingError.
        if not snapshot:
            return self._publish_empty_index(
                knowledge_base_id,
                started_mono=started_mono,
                progress_callback=progress_callback,
                expected_active_index_version_id=expected_active_index_version_id,
            )

        ready_revision_ids = tuple(
            revision.id for revision in snapshot if revision.status == "ready"
        )
        index_version_id = str(uuid.uuid4())
        embedding_version = self.provider.embedding_version
        model_key = self.provider.model_key
        dimensions = self.provider.dimensions

        # Persist the building row on an independent connection before the
        # risky work so a later caller rollback cannot erase it — and so this
        # marker does not commit unrelated work on the caller's session.
        self._persist_building_marker(
            index_version_id=index_version_id,
            knowledge_base_id=knowledge_base_id,
            embedding_version=embedding_version,
            model_key=model_key,
        )

        document_count = 0
        chunk_count = 0
        embedding_count = 0
        try:
            document_ids = {revision.document_id for revision in snapshot}
            document_count = len(document_ids)
            self._validate_snapshot_consistency(snapshot)

            all_chunks: list[tuple[str, str]] = []  # (chunk_id, text)
            for revision in snapshot:
                chunks = self.repository.list_chunks(revision.id)
                if not chunks:
                    raise IndexingError(f"revision {revision.id} has no chunks")
                for chunk in chunks:
                    meta_hash = chunk.metadata.get("chunk_config_hash")
                    if (
                        meta_hash is not None
                        and meta_hash != revision.chunk_config_hash
                    ):
                        raise IndexingError(
                            f"chunk {chunk.id} chunk_config_hash does not match "
                            f"revision {revision.id}"
                        )
                    all_chunks.append((chunk.id, chunk.text))
            chunk_count = len(all_chunks)

            records: list[EmbeddingRecord] = []
            for start in range(0, len(all_chunks), self.batch_size):
                batch = all_chunks[start : start + self.batch_size]
                texts = [text for _, text in batch]
                try:
                    vectors = self.provider.embed_documents(texts)
                except EmbeddingProviderError:
                    raise
                except Exception as exc:  # noqa: BLE001 - map provider failures
                    raise EmbeddingProviderError(str(exc)) from exc
                validate_embedding_batch(
                    vectors,
                    expected_count=len(batch),
                    dimensions=dimensions,
                )
                for (chunk_id, _text), vector in zip(batch, vectors, strict=True):
                    records.append(
                        EmbeddingRecord(
                            chunk_id=chunk_id,
                            index_version_id=index_version_id,
                            embedding_version=embedding_version,
                            model_key=model_key,
                            dimensions=dimensions,
                            vector=tuple(float(value) for value in vector),
                        )
                    )
                if progress_callback is not None:
                    progress_callback()

            self.vector_store.upsert_embeddings(records)
            embedding_count = len(records)
            self._validate_persisted_index(
                index_version_id=index_version_id,
                expected_chunk_ids=tuple(chunk_id for chunk_id, _ in all_chunks),
                dimensions=dimensions,
                embedding_version=embedding_version,
                model_key=model_key,
            )

            if progress_callback is not None:
                # The last lease/cancel check must happen immediately before
                # publication; a completed batch is not yet a committed index.
                progress_callback()
            revision_ids = tuple(revision.id for revision in snapshot)
            self._publish_index(
                knowledge_base_id=knowledge_base_id,
                index_version_id=index_version_id,
                revision_ids=revision_ids,
                expected_active_index_version_id=expected_active_index_version_id,
            )
            self.session.flush()
            result = IndexResult(
                index_version_id=index_version_id,
                knowledge_base_id=knowledge_base_id,
                embedding_version=embedding_version,
                document_count=document_count,
                chunk_count=chunk_count,
                embedding_count=embedding_count,
                published=True,
            )
            duration_ms = round((time.perf_counter() - started_mono) * 1000.0, 3)
            logger.info(
                "index_build_succeeded",
                extra=log_extra(
                    knowledge_base_id=knowledge_base_id,
                    index_version_id=index_version_id,
                    embedding_version=embedding_version,
                    embedding_provider=self.provider_kind,
                    model_key=model_key,
                    document_count=document_count,
                    chunk_count=chunk_count,
                    embedding_count=embedding_count,
                    duration_ms=duration_ms,
                    version=__version__,
                    result="succeeded",
                ),
            )
            return result
        except Exception as exc:
            duration_ms = round((time.perf_counter() - started_mono) * 1000.0, 3)
            logger.warning(
                "index_build_failed",
                extra=log_extra(
                    knowledge_base_id=knowledge_base_id,
                    index_version_id=index_version_id,
                    embedding_version=embedding_version,
                    embedding_provider=self.provider_kind,
                    model_key=model_key,
                    document_count=document_count,
                    chunk_count=chunk_count,
                    embedding_count=embedding_count,
                    duration_ms=duration_ms,
                    version=__version__,
                    result="failed",
                    error=type(exc).__name__,
                ),
            )
            failed_revision_ids = (
                () if isinstance(exc, StaleIndexSnapshotError) else ready_revision_ids
            )
            self._persist_build_failed(index_version_id, failed_revision_ids)
            raise

    def _publish_empty_index(
        self,
        knowledge_base_id: str,
        *,
        started_mono: float,
        progress_callback: Callable[[], None] | None = None,
        expected_active_index_version_id: str | None,
    ) -> IndexResult:
        """Publish a zero-embedding active index, superseding any prior active.

        Used after a complete sync sweep leaves no ready/active revisions so
        queries stop serving content that was deactivated or never ingested.
        """

        index_version_id = str(uuid.uuid4())
        embedding_version = self.provider.embedding_version
        model_key = self.provider.model_key
        self._persist_building_marker(
            index_version_id=index_version_id,
            knowledge_base_id=knowledge_base_id,
            embedding_version=embedding_version,
            model_key=model_key,
        )
        try:
            self._validate_persisted_index(
                index_version_id=index_version_id,
                expected_chunk_ids=(),
                dimensions=self.provider.dimensions,
                embedding_version=embedding_version,
                model_key=model_key,
            )
            if progress_callback is not None:
                progress_callback()
            self._publish_index(
                knowledge_base_id=knowledge_base_id,
                index_version_id=index_version_id,
                revision_ids=(),
                expected_active_index_version_id=expected_active_index_version_id,
            )
            self.session.flush()
            result = IndexResult(
                index_version_id=index_version_id,
                knowledge_base_id=knowledge_base_id,
                embedding_version=embedding_version,
                document_count=0,
                chunk_count=0,
                embedding_count=0,
                published=True,
            )
            duration_ms = round((time.perf_counter() - started_mono) * 1000.0, 3)
            logger.info(
                "index_build_succeeded",
                extra=log_extra(
                    knowledge_base_id=knowledge_base_id,
                    index_version_id=index_version_id,
                    embedding_version=embedding_version,
                    embedding_provider=self.provider_kind,
                    model_key=model_key,
                    document_count=0,
                    chunk_count=0,
                    embedding_count=0,
                    duration_ms=duration_ms,
                    version=__version__,
                    result="succeeded",
                    empty_snapshot=True,
                ),
            )
            return result
        except Exception as exc:
            duration_ms = round((time.perf_counter() - started_mono) * 1000.0, 3)
            logger.warning(
                "index_build_failed",
                extra=log_extra(
                    knowledge_base_id=knowledge_base_id,
                    index_version_id=index_version_id,
                    embedding_version=embedding_version,
                    embedding_provider=self.provider_kind,
                    model_key=model_key,
                    document_count=0,
                    chunk_count=0,
                    embedding_count=0,
                    duration_ms=duration_ms,
                    version=__version__,
                    result="failed",
                    error=type(exc).__name__,
                    empty_snapshot=True,
                ),
            )
            self._persist_build_failed(index_version_id, ())
            raise

    def _publish_index(
        self,
        *,
        knowledge_base_id: str,
        index_version_id: str,
        revision_ids: tuple[str, ...],
        expected_active_index_version_id: str | None,
    ) -> None:
        try:
            self.repository.publish_index(
                knowledge_base_id,
                index_version_id,
                revision_ids,
                expected_active_index_version_id=expected_active_index_version_id,
                require_current=True,
            )
        except RepositoryStaleIndexSnapshotError as exc:
            raise StaleIndexSnapshotError(str(exc)) from exc

    def _validate_snapshot_consistency(
        self, snapshot: Sequence[RevisionRecord]
    ) -> None:
        config_hashes = {revision.chunk_config_hash for revision in snapshot}
        if len(config_hashes) != 1:
            raise IndexingError(
                "snapshot revisions have inconsistent chunk_config_hash values"
            )
        only_hash = next(iter(config_hashes))
        if only_hash != self.chunk_config_hash:
            raise IndexingError(
                "snapshot chunk_config_hash does not match indexing config: "
                f"{only_hash} != {self.chunk_config_hash}"
            )
        content_hashes = [revision.content_hash for revision in snapshot]
        if any(not value for value in content_hashes):
            raise IndexingError("snapshot revision missing content_hash")

    def _validate_persisted_index(
        self,
        *,
        index_version_id: str,
        expected_chunk_ids: Sequence[str],
        dimensions: int,
        embedding_version: str,
        model_key: str,
    ) -> None:
        from sqlalchemy import func, select

        from rag_anchor.db.models import ChunkEmbedding

        rows = self.session.scalars(
            select(ChunkEmbedding).where(
                ChunkEmbedding.index_version_id == index_version_id
            )
        ).all()
        if len(rows) != len(expected_chunk_ids):
            raise IndexingError(
                f"embedding count mismatch: expected {len(expected_chunk_ids)}, "
                f"got {len(rows)}"
            )
        persisted_ids = {row.chunk_id for row in rows}
        expected_ids = set(expected_chunk_ids)
        if persisted_ids != expected_ids:
            raise IndexingError(
                "persisted embeddings do not cover the snapshot chunk set"
            )
        for row in rows:
            if row.dimensions != dimensions:
                raise IndexingError(
                    f"persisted embedding dimension mismatch for chunk {row.chunk_id}"
                )
            if len(row.vector) != dimensions:
                raise IndexingError(
                    f"persisted vector length mismatch for chunk {row.chunk_id}"
                )
            if row.embedding_version != embedding_version:
                raise IndexingError(
                    f"persisted embedding_version mismatch for chunk {row.chunk_id}"
                )
            if row.model_key != model_key:
                raise IndexingError(
                    f"persisted model_key mismatch for chunk {row.chunk_id}"
                )

        # Coverage sanity: unique chunk count equals embedding rows.
        distinct = self.session.scalar(
            select(func.count(func.distinct(ChunkEmbedding.chunk_id))).where(
                ChunkEmbedding.index_version_id == index_version_id
            )
        )
        if distinct != len(expected_chunk_ids):
            raise IndexingError("duplicate or missing embeddings after persist")

    def _bound_engine(self) -> Engine | None:
        get_bind = getattr(self.session, "get_bind", None)
        if not callable(get_bind):
            return None
        try:
            bound = get_bind()
        except Exception:  # noqa: BLE001
            return None
        return bound if isinstance(bound, Engine) else None

    def _persist_building_marker(
        self,
        *,
        index_version_id: str,
        knowledge_base_id: str,
        embedding_version: str,
        model_key: str,
    ) -> None:
        """Insert the building IndexVersion without committing caller work."""

        payload = IndexVersion(
            id=index_version_id,
            knowledge_base_id=knowledge_base_id,
            embedding_version=embedding_version,
            model_key=model_key,
            chunk_config_hash=self.chunk_config_hash,
            status="building",
        )
        engine = self._bound_engine()
        if engine is not None:
            from sqlalchemy.orm import sessionmaker

            marker_factory = sessionmaker(
                bind=engine, expire_on_commit=False, autoflush=False
            )
            marker_session = marker_factory()
            try:
                # KB must already be durable (ingest/bootstrap commits it).
                marker_session.add(payload)
                marker_session.commit()
            except Exception:
                marker_session.rollback()
                raise
            finally:
                marker_session.close()
            return

        # Sessions without a real bind (rare test doubles): keep prior behavior.
        self.session.add(payload)
        self.session.flush()
        commit = getattr(self.session, "commit", None)
        if callable(commit):
            commit()

    def _persist_build_failed(
        self,
        index_version_id: str,
        ready_revision_ids: Sequence[str],
    ) -> None:
        """Persist failed markers so they survive the caller's rollback."""

        engine = self._bound_engine()

        if engine is not None:
            from sqlalchemy.orm import sessionmaker

            marker_factory = sessionmaker(
                bind=engine, expire_on_commit=False, autoflush=False
            )
            marker_session = marker_factory()
            try:
                self._apply_failure_marks(
                    marker_session, index_version_id, ready_revision_ids
                )
                marker_session.commit()
            except Exception:  # noqa: BLE001 - still re-raise original below
                marker_session.rollback()
                raise
            finally:
                marker_session.close()
            rollback = getattr(self.session, "rollback", None)
            if callable(rollback):
                rollback()
            return

        self._apply_failure_marks(self.session, index_version_id, ready_revision_ids)
        self.session.flush()

    def _apply_failure_marks(
        self,
        session: Session,
        index_version_id: str,
        ready_revision_ids: Sequence[str],
    ) -> None:
        index_version = session.get(IndexVersion, index_version_id)
        if index_version is not None and index_version.status == "building":
            index_version.status = "failed"
        if session is self.session:
            for revision_id in ready_revision_ids:
                try:
                    self.repository.set_revision_status(revision_id, "failed")
                except ValueError:
                    continue
            return
        from rag_anchor.db.repositories import SqlAlchemyDocumentRepository

        repository = SqlAlchemyDocumentRepository(session)
        for revision_id in ready_revision_ids:
            try:
                repository.set_revision_status(revision_id, "failed")
            except ValueError:
                continue

    def _mark_build_failed(
        self,
        index_version_id: str,
        ready_revision_ids: Sequence[str],
    ) -> None:
        self._apply_failure_marks(self.session, index_version_id, ready_revision_ids)
