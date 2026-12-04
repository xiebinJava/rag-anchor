"""Knowledge-base snapshot indexing and atomic publish."""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, load_only

from rag_anchor import __version__
from rag_anchor.config import Settings, get_settings
from rag_anchor.db.bootstrap import ensure_default_knowledge_base
from rag_anchor.db.models import ChunkEmbedding, Document, IndexVersion, KnowledgeBase
from rag_anchor.db.repositories import (
    DocumentRepository,
    RevisionRecord,
    SqlAlchemyDocumentRepository,
    approved_cloud_revision,
    lock_knowledge_base,
    mark_ready_revisions_failed,
)
from rag_anchor.db.repositories import (
    IndexVersionChangedError as RepositoryIndexVersionChangedError,
)
from rag_anchor.db.repositories import (
    StaleIndexSnapshotError as RepositoryStaleIndexSnapshotError,
)
from rag_anchor.embeddings.models import IndexResult
from rag_anchor.embeddings.provider import (
    EmbeddingProvider,
    EmbeddingProviderError,
    ObservedDocumentEmbedder,
    build_embedding_provider,
    validate_embedding_batch,
)
from rag_anchor.fingerprints import canonical_digest
from rag_anchor.observability.trace import log_extra
from rag_anchor.providers.identity import (
    ModelEvidence,
    ModelEvidenceCoverage,
    evidence_coverage,
    model_service_key,
)
from rag_anchor.rag.vector_store import EmbeddingRecord, PgVectorStore, VectorStore
from rag_anchor.sources.cloud_access import approved_binding, current_source, probe
from rag_anchor.sources.cloud_docs import (
    CLOUD_SOURCE_TYPE,
    CloudSourceError,
    CloudTarget,
)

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
    """The selected content or its authorization changed during a build."""


class IndexVersionChangedError(StaleIndexSnapshotError):
    """A concurrent publication advanced the library's active pointer."""


class DocumentIndexRequiresRebuild(IndexingError):
    """A document cannot publish with the vectors in the current index."""


@dataclass(frozen=True, slots=True)
class CloudIndexPublication:
    """Publish a specific cloud candidate supplied by a leased sync run."""

    document_id: str
    revision_id: str
    verify_remote: Callable[[], None]
    apply_source: Callable[[], tuple[int, str]]


@dataclass(slots=True)
class DefaultIndexingService:
    """Build embeddings for a KB snapshot and publish only after validation.

    Use the newest publishable ready revision per document, then fall back to
    the active revision. A reparse candidate requires its own approval.
    Each build creates an index version. A failed embedding call preserves
    staged revisions for a later build. Invalid staged data is marked failed.
    Build and failure markers are committed separately from the caller's work.
    """

    repository: DocumentRepository
    vector_store: VectorStore
    provider: EmbeddingProvider
    session: Session
    chunk_config_hash: str
    batch_size: int = _DEFAULT_BATCH_SIZE
    provider_kind: str = "fake"
    settings: Settings | None = None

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
            settings=resolved,
        )

    def build_index(
        self,
        knowledge_base_id: str,
        *,
        progress_callback: Callable[[], None] | None = None,
        reparse_id: str | None = None,
        document_id: str | None = None,
        target_revision_id: str | None = None,
        before_publish: Callable[[], None] | None = None,
        cloud_publication: CloudIndexPublication | None = None,
        active_only: bool = False,
    ) -> IndexResult:
        started_mono = time.perf_counter()
        ensure_default_knowledge_base(self.session)
        knowledge_base = self.session.get(KnowledgeBase, knowledge_base_id)
        if knowledge_base is None:
            raise IndexingError(f"knowledge base not found: {knowledge_base_id}")
        if document_id is not None:
            if knowledge_base.status != "active":
                raise StaleIndexSnapshotError("knowledge base is not active")
            if reparse_id is not None:
                raise IndexingError("document publication cannot approve a reparse")
        expected_active_index_version_id = knowledge_base.active_index_version_id

        if cloud_publication is not None or active_only:
            if (
                document_id is not None
                or reparse_id is not None
                or not isinstance(self.repository, SqlAlchemyDocumentRepository)
            ):
                raise IndexingError("cloud publication requires its guarded repository")
            snapshot = self.repository.list_snapshot_revisions(
                knowledge_base_id,
                active_only=True,
                sync_candidate_id=cloud_publication.revision_id
                if cloud_publication
                else None,
            )
        elif reparse_id is None and document_id is None:
            snapshot = self.repository.list_snapshot_revisions(knowledge_base_id)
        elif isinstance(self.repository, SqlAlchemyDocumentRepository):
            try:
                snapshot = self.repository.list_snapshot_revisions(
                    knowledge_base_id, reparse_id=reparse_id, document_id=document_id
                )
            except RepositoryStaleIndexSnapshotError as exc:
                raise StaleIndexSnapshotError(str(exc)) from exc
        else:
            raise IndexingError("scoped publication requires a guarded repository")
        selected_revision_id = None
        if document_id is not None:
            selected_revision_id = next(
                revision.id
                for revision in snapshot
                if revision.document_id == document_id
            )
            if (
                target_revision_id is not None
                and selected_revision_id != target_revision_id
            ):
                raise StaleIndexSnapshotError("document revision changed")
        # Complete empty snapshot (empty source / all docs deactivated) must
        # still publish so the prior active index cannot keep serving deleted
        # content. Do not fail the Job with IndexingError.
        if not snapshot:
            return self._publish_empty_index(
                knowledge_base_id,
                started_mono=started_mono,
                progress_callback=progress_callback,
                before_publish=before_publish,
                expected_active_index_version_id=expected_active_index_version_id,
            )

        cloud_document_ids: frozenset[str] = frozenset()
        if isinstance(self.repository, SqlAlchemyDocumentRepository):
            cloud_document_ids = frozenset(
                self.session.scalars(
                    select(Document.id).where(
                        Document.id.in_(
                            [revision.document_id for revision in snapshot]
                        ),
                        Document.source_type == CLOUD_SOURCE_TYPE,
                    )
                ).all()
            )
        if cloud_publication is not None:
            cloud_document_ids -= {cloud_publication.document_id}
        ready_revision_ids = tuple(
            revision.id
            for revision in snapshot
            if revision.status == "ready"
            and revision.reparse_id is None
            and revision.document_id not in cloud_document_ids
        )
        index_version_id = str(uuid.uuid4())
        embedding_version = self.provider.embedding_version
        model_key = self.provider.model_key
        dimensions = self.provider.dimensions

        config_hashes = {revision.chunk_config_hash for revision in snapshot}
        snapshot_config_hash = (
            next(iter(config_hashes))
            if len(config_hashes) == 1
            else "set-v1:"
            + hashlib.sha256(
                json.dumps(
                    {"hashes": sorted(config_hashes), "version": "chunk-config-set-v1"},
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
        )

        # Persist the building row on an independent connection before the
        # risky work so a later caller rollback cannot erase it — and so this
        # marker does not commit unrelated work on the caller's session.
        self._persist_building_marker(
            index_version_id=index_version_id,
            knowledge_base_id=knowledge_base_id,
            embedding_version=embedding_version,
            model_key=model_key,
            chunk_config_hash=snapshot_config_hash,
        )

        document_count = 0
        chunk_count = 0
        embedding_count = 0
        try:
            document_ids = {revision.document_id for revision in snapshot}
            document_count = len(document_ids)
            self._validate_snapshot_consistency(snapshot)

            initial_cloud_proofs = self._verify_cloud_publication(
                knowledge_base_id,
                snapshot,
                cloud_document_ids,
                progress_callback,
                verify_active=True,
                preserve_retry_after=active_only or cloud_publication is not None,
            )

            if cloud_publication is not None:
                cloud_publication.verify_remote()
            chunks_to_embed: list[tuple[str, str]] = []
            retained_chunk_ids: list[str] = []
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
                    if cloud_publication is not None or active_only:
                        embed = expected_active_index_version_id is None or (
                            cloud_publication is not None
                            and revision.document_id == cloud_publication.document_id
                        )
                    else:
                        embed = document_id in (None, revision.document_id)
                    if embed:
                        chunks_to_embed.append((chunk.id, chunk.text))
                    else:
                        retained_chunk_ids.append(chunk.id)
            expected_chunk_ids = retained_chunk_ids + [
                chunk_id for chunk_id, _ in chunks_to_embed
            ]
            chunk_count = len(expected_chunk_ids)
            previous_evidence = None
            if retained_chunk_ids:
                previous_evidence = self._copy_retained_embeddings(
                    knowledge_base_id=knowledge_base_id,
                    source_index_version_id=expected_active_index_version_id,
                    target_index_version_id=index_version_id,
                    chunk_ids=retained_chunk_ids,
                )
                if progress_callback is not None:
                    progress_callback()

            records: list[EmbeddingRecord] = []
            observations: list[ModelEvidence | None] = []
            for start in range(0, len(chunks_to_embed), self.batch_size):
                batch = chunks_to_embed[start : start + self.batch_size]
                texts = [text for _, text in batch]
                try:
                    if isinstance(self.provider, ObservedDocumentEmbedder):
                        observed = self.provider.embed_documents_observed(texts)
                        vectors = observed.vectors
                        observations.extend(observed.evidence or (None,))
                    else:
                        vectors = self.provider.embed_documents(texts)
                        observations.append(None)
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

            model_evidence = evidence_coverage(observations)
            if previous_evidence is not None:
                if model_evidence.status == "conflict" or (
                    previous_evidence.identity is not None
                    and any(
                        entry is not None and entry != previous_evidence.identity
                        for entry in observations
                    )
                ):
                    raise DocumentIndexRequiresRebuild()
                if (
                    previous_evidence.status == "verified"
                    and model_evidence.status != "verified"
                ):
                    raise DocumentIndexRequiresRebuild()
                if previous_evidence.status != "verified":
                    model_evidence = model_evidence.model_copy(
                        update={"status": "unverified", "identity": None}
                    )
            self.vector_store.upsert_embeddings(records)
            embedding_count = len(records) + len(retained_chunk_ids)
            self._validate_persisted_index(
                index_version_id=index_version_id,
                expected_chunk_ids=expected_chunk_ids,
                dimensions=dimensions,
                embedding_version=embedding_version,
                model_key=model_key,
            )

            proofs = self._verify_cloud_publication(
                knowledge_base_id, snapshot, cloud_document_ids, progress_callback
            )
            if proofs != initial_cloud_proofs:
                raise StaleIndexSnapshotError(
                    "cloud source state changed while building"
                )
            if progress_callback is not None:
                # The last lease/cancel check must happen immediately before
                # publication; a completed batch is not yet a committed index.
                progress_callback()
            if document_id is not None:
                current = lock_knowledge_base(self.session, knowledge_base_id)
                if current is None or current.status != "active":
                    raise StaleIndexSnapshotError("knowledge base is not active")
                assert isinstance(self.repository, SqlAlchemyDocumentRepository)
                document = self.session.get(
                    Document, document_id, populate_existing=True
                )
                target = (
                    self.repository.get_publishable_document_revision(document)
                    if document is not None
                    else None
                )
                if target is None or target.id != selected_revision_id:
                    raise StaleIndexSnapshotError("document revision changed")
            revision_ids = tuple(revision.id for revision in snapshot)
            if cloud_publication is not None:
                cloud_publication.verify_remote()
            if active_only or cloud_publication is not None:
                current = lock_knowledge_base(self.session, knowledge_base_id)
                if current is None or current.status != "active":
                    raise StaleIndexSnapshotError("knowledge base is not active")
            if before_publish is not None:
                before_publish()
            if cloud_publication is not None:
                proofs[cloud_publication.revision_id] = cloud_publication.apply_source()
            self._publish_index(
                knowledge_base_id=knowledge_base_id,
                index_version_id=index_version_id,
                revision_ids=revision_ids,
                expected_active_index_version_id=expected_active_index_version_id,
                cloud_proofs=proofs,
                reparse_id=reparse_id,
                document_id=document_id,
                model_evidence=model_evidence,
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
                ()
                if document_id is not None
                or isinstance(exc, (StaleIndexSnapshotError, EmbeddingProviderError))
                else ready_revision_ids
            )
            self._persist_build_failed(index_version_id, failed_revision_ids)
            raise

    def _copy_retained_embeddings(
        self,
        *,
        knowledge_base_id: str,
        source_index_version_id: str | None,
        target_index_version_id: str,
        chunk_ids: Sequence[str],
    ) -> ModelEvidenceCoverage:
        if not isinstance(self.vector_store, PgVectorStore):
            raise IndexingError("document publication requires vector reuse")
        if source_index_version_id is None:
            raise DocumentIndexRequiresRebuild()
        previous = self.session.get(IndexVersion, source_index_version_id)
        if (
            previous is None
            or previous.knowledge_base_id != knowledge_base_id
            or previous.model_key != self.provider.model_key
            or previous.embedding_version != self.provider.embedding_version
            or previous.embedding_provider_fingerprint != self._provider_fingerprint()
        ):
            raise DocumentIndexRequiresRebuild()
        if previous.status != "active":
            raise IndexVersionChangedError("active index changed while building")
        try:
            evidence = ModelEvidenceCoverage.model_validate(
                previous.embedding_evidence or {"status": "unverified"}
            )
        except ValidationError as exc:
            raise DocumentIndexRequiresRebuild() from exc
        if evidence.status == "conflict":
            raise DocumentIndexRequiresRebuild()
        count = self.vector_store.copy_compatible_embeddings(
            source_index_version_id=source_index_version_id,
            target_index_version_id=target_index_version_id,
            chunk_ids=chunk_ids,
            embedding_version=self.provider.embedding_version,
            model_key=self.provider.model_key,
            dimensions=self.provider.dimensions,
        )
        if count != len(chunk_ids):
            raise DocumentIndexRequiresRebuild()
        return evidence

    def _provider_fingerprint(self) -> str:
        endpoint = (
            self.settings.embedding_endpoint if self.settings is not None else None
        )
        return canonical_digest(
            [
                "embedding-provider-v1",
                self.provider_kind,
                model_service_key(endpoint) if self.provider_kind != "fake" else None,
                self.provider.model_key,
                self.provider.embedding_version,
                self.provider.dimensions,
            ]
        )

    def _publish_empty_index(
        self,
        knowledge_base_id: str,
        *,
        started_mono: float,
        progress_callback: Callable[[], None] | None = None,
        before_publish: Callable[[], None] | None = None,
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
            if before_publish is not None:
                before_publish()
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

    def _verify_cloud_publication(
        self,
        kb_id: str,
        snapshot: Sequence[RevisionRecord],
        doc_ids: frozenset[str],
        checkpoint: Callable[[], None] | None,
        *,
        verify_active: bool = False,
        preserve_retry_after: bool = False,
    ) -> dict[str, tuple[int, str]]:
        if not doc_ids:
            return {}
        settings = self.settings or get_settings()
        selected = {revision.document_id: revision for revision in snapshot}
        with Session(bind=self.session.get_bind()) as check:
            scope = approved_binding(check, settings, kb_id)
            if scope is None:
                raise StaleIndexSnapshotError("cloud source scope is unavailable")
            candidates: list[tuple[RevisionRecord, CloudTarget, int, int]] = []
            for document_id in doc_ids:
                source = current_source(check, document_id)
                if source is None or not source.allowed or not scope.matches(source):
                    raise StaleIndexSnapshotError("cloud source access changed")
                revision = selected[document_id]
                remote_revision = approved_cloud_revision(check, revision.id, scope.key)
                if remote_revision is None:
                    raise StaleIndexSnapshotError("cloud revision approval changed")
                candidates.append(
                    (revision, scope.target(source), source.generation, remote_revision)
                )
            check.rollback()
            proofs: dict[str, tuple[int, str]] = {}
            for revision, target, generation, remote_revision in candidates:
                if revision.status == "ready" or verify_active:
                    if checkpoint is not None:
                        checkpoint()
                    try:
                        current_revision = probe(
                            check, settings, scope, target, generation
                        )
                    except CloudSourceError as exc:
                        if preserve_retry_after and exc.retry_after is not None:
                            raise
                        raise StaleIndexSnapshotError(exc.reason) from None
                    if (
                        revision.status == "ready"
                        and current_revision != remote_revision
                    ):
                        raise StaleIndexSnapshotError("source_changed")
                proofs[revision.id] = (generation, scope.key)
        return proofs

    def _publish_index(
        self,
        *,
        knowledge_base_id: str,
        index_version_id: str,
        revision_ids: tuple[str, ...],
        expected_active_index_version_id: str | None,
        cloud_proofs: dict[str, tuple[int, str]] | None = None,
        reparse_id: str | None = None,
        document_id: str | None = None,
        model_evidence: ModelEvidenceCoverage | None = None,
    ) -> None:
        try:
            if cloud_proofs or reparse_id is not None or document_id is not None:
                if not isinstance(self.repository, SqlAlchemyDocumentRepository):
                    raise StaleIndexSnapshotError(
                        "publishing this snapshot requires a guarded repository"
                    )
                self.repository.publish_index(
                    knowledge_base_id,
                    index_version_id,
                    revision_ids,
                    expected_active_index_version_id=expected_active_index_version_id,
                    require_current=True,
                    cloud_proofs=cloud_proofs,
                    **({"reparse_id": reparse_id} if reparse_id is not None else {}),
                    **({"document_id": document_id} if document_id is not None else {}),
                )
            else:
                self.repository.publish_index(
                    knowledge_base_id,
                    index_version_id,
                    revision_ids,
                    expected_active_index_version_id=expected_active_index_version_id,
                    require_current=True,
                )
            if isinstance(self.repository, SqlAlchemyDocumentRepository):
                index = self.session.get(IndexVersion, index_version_id)
                assert index is not None
                index.embedding_evidence = (
                    model_evidence or evidence_coverage(())
                ).model_dump(mode="json")
        except RepositoryIndexVersionChangedError as exc:
            raise IndexVersionChangedError(str(exc)) from exc
        except RepositoryStaleIndexSnapshotError as exc:
            raise StaleIndexSnapshotError(str(exc)) from exc

    def _validate_snapshot_consistency(
        self, snapshot: Sequence[RevisionRecord]
    ) -> None:
        if any(not revision.chunk_config_hash for revision in snapshot):
            raise IndexingError("snapshot revision missing chunk_config_hash")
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
        rows = self.session.scalars(
            select(ChunkEmbedding)
            .where(
                ChunkEmbedding.index_version_id == index_version_id,
                func.vector_dims(ChunkEmbedding.vector) == dimensions,
            )
            .options(
                load_only(
                    ChunkEmbedding.chunk_id,
                    ChunkEmbedding.dimensions,
                    ChunkEmbedding.embedding_version,
                    ChunkEmbedding.model_key,
                )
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
        chunk_config_hash: str | None = None,
    ) -> None:
        """Insert the building IndexVersion without committing caller work."""

        payload = IndexVersion(
            id=index_version_id,
            knowledge_base_id=knowledge_base_id,
            embedding_version=embedding_version,
            model_key=model_key,
            embedding_provider_fingerprint=self._provider_fingerprint(),
            chunk_config_hash=(
                self.chunk_config_hash
                if chunk_config_hash is None
                else chunk_config_hash
            ),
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
        if isinstance(self.repository, SqlAlchemyDocumentRepository):
            mark_ready_revisions_failed(session, ready_revision_ids)
            return
        for revision_id in ready_revision_ids:
            try:
                self.repository.set_revision_status(revision_id, "failed")
            except ValueError:
                continue

    def _mark_build_failed(
        self,
        index_version_id: str,
        ready_revision_ids: Sequence[str],
    ) -> None:
        self._apply_failure_marks(self.session, index_version_id, ready_revision_ids)
