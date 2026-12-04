"""Sync enabled bindings into existing ingest/index pipelines.

Checkpoint durability / retry resume (best-effort, M3):
- After each successfully processed page, the sync_run checkpoint is committed so
  a crash or lease reclaim does not lose confirmed pages.
- Pending ready revision ids are stored on the checkpoint and associated with the
  sync_run so a resume-then-fail path can discard *all* staged pages (fail-closed).
- On a later attempt of the *same* ``job_id``, an incomplete ``running``/``failed``
  sync_run for that binding is resumed from its checkpoint (adapter pages are
  re-fetched when needed; ingest skips unchanged fingerprints).
- A brand-new sync job always starts a fresh sync_run. Incomplete sweeps
  (``complete=false``) never succeed and never deactivate missing documents.
- M3 sync is a full ref enumeration with content-hash idempotency. When a
  DocumentRef carries content_fingerprint, fetch is skipped if that fingerprint
  already matches an ingested revision. True updated_at-filtered listing APIs
  remain deferred beyond M3.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor import __version__
from rag_anchor.api.errors import redacted_exception_summary
from rag_anchor.config import Settings
from rag_anchor.db.models import (
    Document,
    DocumentRetirement,
    DocumentRevision,
    KnowledgeBase,
    KnowledgeSourceBinding,
    SyncRun,
)
from rag_anchor.db.repositories import lock_knowledge_base, mark_ready_revisions_failed
from rag_anchor.documents.ingestion import DefaultIngestionService, document_id_for
from rag_anchor.documents.models import SourceDocument
from rag_anchor.embeddings.indexing import DefaultIndexingService
from rag_anchor.jobs.retry import PermanentJobError
from rag_anchor.observability import metrics as obs_metrics
from rag_anchor.observability.trace import log_extra
from rag_anchor.rag.readiness import clear_ready_cache
from rag_anchor.sources.cloud_docs import CLOUD_SOURCE_TYPE
from rag_anchor.sources.contracts import AuthError, ScopeError, SourceAdapter
from rag_anchor.sources.remote import FIXTURE_SOURCE_TYPE, FixtureRemoteAdapter
from rag_anchor.sync.checkpoint import (
    empty_checkpoint,
    is_complete,
    merge_page,
    pending_revision_ids,
    seen_ids,
    with_pending_revision_ids,
)
from rag_anchor.sync.models import SyncRunRecord

if TYPE_CHECKING:
    from rag_anchor.jobs.lease import ExecutionContext

logger = logging.getLogger("rag_anchor.sync")

_DEFAULT_FIXTURE_ROOT = Path(__file__).resolve().parents[3] / "fixtures" / "sync"


class SyncService:
    """Run KB sync for all enabled bindings, fail-closed on scope/auth errors."""

    def __init__(
        self,
        session: Session,
        settings: Settings,
        *,
        fixture_root: Path | None = None,
        adapter_factory: Any | None = None,
    ) -> None:
        self._session = session
        self._settings = settings
        self._fixture_root = fixture_root or _DEFAULT_FIXTURE_ROOT
        self._adapter_factory = adapter_factory or self._default_adapter

    def run_knowledge_base(
        self,
        knowledge_base_id: str,
        *,
        job_id: str | None,
        execution: ExecutionContext | None = None,
    ) -> None:
        bindings = self._session.scalars(
            select(KnowledgeSourceBinding)
            .where(
                KnowledgeSourceBinding.knowledge_base_id == knowledge_base_id,
                KnowledgeSourceBinding.enabled.is_(True),
                KnowledgeSourceBinding.source_type != CLOUD_SOURCE_TYPE,
                KnowledgeSourceBinding.deleted_at.is_(None),
            )
            .order_by(KnowledgeSourceBinding.created_at.asc())
        ).all()
        if not bindings:
            raise PermanentJobError(
                f"no enabled source bindings for knowledge base: {knowledge_base_id}"
            )
        for binding in bindings:
            if execution is not None:
                execution.checkpoint(self._session)
            self._sync_binding(binding, job_id=job_id, execution=execution)
        if execution is not None:
            execution.checkpoint(self._session)

        def _on_batch() -> None:
            if execution is not None:
                execution.checkpoint(self._session)

        indexing = DefaultIndexingService.create(self._session, settings=self._settings)
        index_result = indexing.build_index(
            knowledge_base_id, progress_callback=_on_batch
        )
        self._session.flush()
        clear_ready_cache()
        if job_id:
            self._write_job_result_json(
                job_id=job_id,
                knowledge_base_id=knowledge_base_id,
                index_result=index_result,
            )

    def list_runs(self, knowledge_base_id: str) -> list[SyncRunRecord]:
        from rag_anchor.api.exceptions import ResourceNotFoundError

        if self._session.get(KnowledgeBase, knowledge_base_id) is None:
            raise ResourceNotFoundError(
                f"knowledge base not found: {knowledge_base_id}"
            )
        rows = self._session.scalars(
            select(SyncRun)
            .where(SyncRun.knowledge_base_id == knowledge_base_id)
            .order_by(SyncRun.started_at.desc())
        ).all()
        return [self._to_record(row) for row in rows]

    def get_run(self, sync_run_id: str) -> SyncRunRecord:
        row = self._session.get(SyncRun, sync_run_id)
        if row is None:
            from rag_anchor.api.exceptions import ResourceNotFoundError

            raise ResourceNotFoundError(f"sync run not found: {sync_run_id}")
        return self._to_record(row)

    def _find_resumable_run(
        self, *, binding_id: str, job_id: str | None
    ) -> SyncRun | None:
        """Best-effort resume of an incomplete run for the same job_id."""

        if not job_id:
            return None
        rows = self._session.scalars(
            select(SyncRun)
            .where(
                SyncRun.job_id == job_id,
                SyncRun.binding_id == binding_id,
                SyncRun.status.in_(("running", "failed")),
            )
            .order_by(SyncRun.started_at.desc())
        ).all()
        for row in rows:
            if not is_complete(row.checkpoint_json):
                return row
        return None

    def _sync_binding(
        self,
        binding: KnowledgeSourceBinding,
        *,
        job_id: str | None,
        execution: ExecutionContext | None = None,
    ) -> SyncRun:
        now = datetime.now(UTC)
        started_mono = time.perf_counter()
        existing = self._find_resumable_run(binding_id=binding.id, job_id=job_id)
        if existing is not None:
            run = existing
            run.status = "running"
            run.finished_at = None
            run.error_message = None
            logger.info(
                "sync_resume_checkpoint",
                extra=log_extra(
                    sync_run_id=run.id,
                    binding_id=binding.id,
                    job_id=job_id,
                    cursor=run.cursor,
                ),
            )
        else:
            run = SyncRun(
                id=str(uuid4()),
                knowledge_base_id=binding.knowledge_base_id,
                binding_id=binding.id,
                job_id=job_id,
                status="running",
                cursor=None,
                checkpoint_json=empty_checkpoint(),
                started_at=now,
                finished_at=None,
                success_count=0,
                skip_count=0,
                fail_count=0,
                error_message=None,
            )
            self._session.add(run)
        self._session.flush()
        checkpoint = dict(run.checkpoint_json or empty_checkpoint())
        # Durable association: resume must clean up pages staged by earlier attempts.
        partial_ready_ids: list[str] = pending_revision_ids(checkpoint)
        try:
            adapter = self._adapter_factory(binding)
            cursor = checkpoint.get("cursor")
            ingest = DefaultIngestionService.create(
                self._session, chunk_config=self._settings.chunk_config()
            )
            while True:
                if execution is not None:
                    execution.checkpoint(self._session)
                page = adapter.list_document_refs(
                    space_id=binding.source_space_id,
                    root_id=binding.source_root_id,
                    cursor=cursor,
                )
                page_ids = [ref.external_id for ref in page.items]
                fetched: list[tuple[SourceDocument, str]] = []
                for ref in page.items:
                    # Check ownership even when a document will be skipped.
                    self._assert_document_identity_available(
                        knowledge_base_id=binding.knowledge_base_id,
                        source_type=binding.source_type,
                        external_id=ref.external_id,
                        binding_id=binding.id,
                    )
                    document_id = document_id_for(
                        binding.knowledge_base_id, binding.source_type, ref.external_id
                    )
                    if self._should_skip_document(document_id, ref.content_fingerprint):
                        run.skip_count += 1
                        continue
                    doc = adapter.fetch_document(ref)
                    fetched.append((doc, adapter.content_fingerprint(doc)))

                if fetched:
                    # Recheck retirement under the publication lock after remote I/O.
                    lock_knowledge_base(self._session, binding.knowledge_base_id)
                for doc, fingerprint in fetched:
                    self._assert_document_identity_available(
                        knowledge_base_id=binding.knowledge_base_id,
                        source_type=doc.source_type,
                        external_id=doc.external_id,
                        binding_id=binding.id,
                    )
                    document_id = document_id_for(
                        binding.knowledge_base_id, doc.source_type, doc.external_id
                    )
                    if self._should_skip_document(document_id, fingerprint):
                        run.skip_count += 1
                        continue
                    staged = ingest.ingest(doc, binding.knowledge_base_id)
                    partial_ready_ids.append(staged.revision_id)
                    run.success_count += 1
                checkpoint = merge_page(
                    checkpoint,
                    external_ids=page_ids,
                    next_cursor=page.next_cursor,
                    complete=page.complete,
                )
                checkpoint = with_pending_revision_ids(checkpoint, partial_ready_ids)
                run.checkpoint_json = checkpoint
                run.cursor = page.next_cursor
                self._session.flush()
                # Durable page boundary so job retry / crash can resume.
                self._session.commit()
                page_duration_ms = round(
                    (time.perf_counter() - started_mono) * 1000.0, 3
                )
                logger.info(
                    "sync_page_committed",
                    extra=log_extra(
                        sync_run_id=run.id,
                        binding_id=binding.id,
                        job_id=job_id,
                        cursor=run.cursor,
                        complete=bool(checkpoint.get("complete")),
                        success_count=int(run.success_count),
                        skip_count=int(run.skip_count),
                        fail_count=int(run.fail_count),
                        pending_revision_count=len(partial_ready_ids),
                        duration_ms=page_duration_ms,
                        version=__version__,
                    ),
                )
                if page.next_cursor is None:
                    break
                cursor = page.next_cursor
            if not is_complete(checkpoint):
                raise PermanentJobError(
                    "incomplete sync sweep: adapter reported complete=false "
                    "with no next cursor; refusing to succeed or publish"
                )
            deactivated = self._deactivate_missing(
                knowledge_base_id=binding.knowledge_base_id,
                source_type=binding.source_type,
                binding_id=binding.id,
                keep_external_ids=seen_ids(checkpoint),
            )
            logger.info(
                "sync_deactivate_missing",
                extra=log_extra(
                    binding_id=binding.id,
                    deactivated=deactivated,
                    job_id=job_id,
                ),
            )
            # Accepted by this successful run; do not discard on later failures.
            checkpoint = with_pending_revision_ids(checkpoint, [])
            run.checkpoint_json = checkpoint
            run.status = "succeeded"
            run.finished_at = datetime.now(UTC)
            self._session.flush()
            self._session.commit()
            obs_metrics.incr("sync_run_succeeded")
            duration_ms = round((time.perf_counter() - started_mono) * 1000.0, 3)
            logger.info(
                "sync_run_succeeded",
                extra=log_extra(
                    **self._sync_terminal_log_fields(
                        run=run,
                        binding=binding,
                        job_id=job_id,
                        duration_ms=duration_ms,
                        result="succeeded",
                        deactivated=deactivated,
                    )
                ),
            )
            return run
        except (AuthError, ScopeError, PermanentJobError) as exc:
            self._fail_closed_discard(run, partial_ready_ids)
            run.status = "failed"
            run.finished_at = datetime.now(UTC)
            run.error_message = redacted_exception_summary(exc)
            run.fail_count += 1
            self._session.flush()
            self._session.commit()
            obs_metrics.incr("sync_run_failed")
            duration_ms = round((time.perf_counter() - started_mono) * 1000.0, 3)
            logger.warning(
                "sync_run_failed",
                extra=log_extra(
                    **self._sync_terminal_log_fields(
                        run=run,
                        binding=binding,
                        job_id=job_id,
                        duration_ms=duration_ms,
                        result="failed",
                        error=run.error_message,
                    )
                ),
            )
            raise
        except Exception as exc:  # noqa: BLE001
            # Lazy imports avoid a runner <-> sync cycle at module import time.
            from rag_anchor.jobs.lease import JobLeaseLost
            from rag_anchor.jobs.runner import JobCancelled

            if isinstance(exc, JobLeaseLost):
                # Keep incomplete checkpoint + staged ready for the next owner.
                checkpoint = with_pending_revision_ids(
                    dict(run.checkpoint_json or empty_checkpoint()),
                    partial_ready_ids,
                )
                run.checkpoint_json = checkpoint
                self._session.commit()
                raise
            # Fail-closed: drop partial ready so later reindex cannot publish them.
            self._fail_closed_discard(run, partial_ready_ids)
            if isinstance(exc, JobCancelled):
                run.status = "cancelled"
                result = "cancelled"
            else:
                run.status = "failed"
                run.fail_count += 1
                result = "failed"
            run.finished_at = datetime.now(UTC)
            run.error_message = redacted_exception_summary(exc)
            self._session.flush()
            self._session.commit()
            obs_metrics.incr("sync_run_failed")
            duration_ms = round((time.perf_counter() - started_mono) * 1000.0, 3)
            logger.warning(
                "sync_run_finished",
                extra=log_extra(
                    **self._sync_terminal_log_fields(
                        run=run,
                        binding=binding,
                        job_id=job_id,
                        duration_ms=duration_ms,
                        result=result,
                        error=run.error_message,
                    )
                ),
            )
            raise

    def _write_job_result_json(
        self,
        *,
        job_id: str,
        knowledge_base_id: str,
        index_result: Any,
    ) -> None:
        """Persist compact sync/index counts onto jobs.result_json for finalize logs."""

        from rag_anchor.db.models import Job

        job = self._session.get(Job, job_id)
        if job is None:
            return
        runs = self._session.scalars(
            select(SyncRun).where(
                SyncRun.job_id == job_id,
                SyncRun.knowledge_base_id == knowledge_base_id,
            )
        ).all()
        job.result_json = {
            "success_count": sum(int(r.success_count) for r in runs),
            "skip_count": sum(int(r.skip_count) for r in runs),
            "fail_count": sum(int(r.fail_count) for r in runs),
            "indexed_chunks": int(getattr(index_result, "chunk_count", 0) or 0),
            "document_count": int(getattr(index_result, "document_count", 0) or 0),
            "embedding_count": int(getattr(index_result, "embedding_count", 0) or 0),
            "index_version_id": getattr(index_result, "index_version_id", None),
            "revision_count": int(getattr(index_result, "document_count", 0) or 0),
        }
        self._session.flush()

    def _sync_terminal_log_fields(
        self,
        *,
        run: SyncRun,
        binding: KnowledgeSourceBinding,
        job_id: str | None,
        duration_ms: float,
        result: str,
        deactivated: int | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "sync_run_id": run.id,
            "binding_id": binding.id,
            "job_id": job_id,
            "knowledge_base_id": binding.knowledge_base_id,
            "success_count": int(run.success_count),
            "skip_count": int(run.skip_count),
            "fail_count": int(run.fail_count),
            "duration_ms": duration_ms,
            "version": __version__,
            "result": result,
        }
        if deactivated is not None:
            fields["deactivated"] = deactivated
        if error is not None:
            fields["error"] = error
        return fields

    def _should_skip_document(self, document_id: str, fingerprint: str | None) -> bool:
        if self._session.get(DocumentRetirement, document_id, populate_existing=True):
            return True
        if not fingerprint:
            return False
        config_hash = self._settings.chunk_config().stable_hash()
        revision = self._session.scalars(
            select(DocumentRevision)
            .where(
                DocumentRevision.document_id == document_id,
                DocumentRevision.content_hash == fingerprint,
                DocumentRevision.chunk_config_hash == config_hash,
                DocumentRevision.status.in_(("ready", "active")),
            )
            .limit(1)
        ).first()
        return revision is not None

    def _binding_known_external_ids(self, binding_id: str) -> set[str]:
        """External ids previously mapped by this binding's sync_runs."""

        rows = self._session.scalars(
            select(SyncRun).where(SyncRun.binding_id == binding_id)
        ).all()
        known: set[str] = set()
        for row in rows:
            known |= seen_ids(row.checkpoint_json)
        return known

    def _assert_document_identity_available(
        self,
        *,
        knowledge_base_id: str,
        source_type: str,
        external_id: str,
        binding_id: str,
    ) -> None:
        """Reject cross-binding collisions for (kb, source_type, external_id).

        Document identity remains ``(knowledge_base_id, source_type, external_id)``.
        Binding replace soft-deletes binding rows, so binding_id is not part of the
        durable identity key; instead external ids must be unique per source_type
        within a knowledge base across all bindings. A document already mapped by
        another binding's sync_run checkpoints is a permanent conflict.
        """

        document_id = document_id_for(knowledge_base_id, source_type, external_id)
        document = self._session.get(Document, document_id)
        if document is None:
            return
        owners = self._bindings_claiming_external_id(
            knowledge_base_id=knowledge_base_id,
            source_type=source_type,
            external_id=external_id,
        )
        foreign = sorted(owner for owner in owners if owner != binding_id)
        if foreign:
            raise PermanentJobError(
                "document identity collision: "
                f"external_id={external_id!r} source_type={source_type!r} "
                f"knowledge_base_id={knowledge_base_id!r} is already mapped by "
                f"binding(s) {foreign}; external_id must be unique per "
                "source_type within a knowledge base"
            )
        # Document exists but no other binding claimed it — this binding may adopt.

    def _bindings_claiming_external_id(
        self,
        *,
        knowledge_base_id: str,
        source_type: str,
        external_id: str,
    ) -> set[str]:
        rows = self._session.scalars(
            select(SyncRun).where(
                SyncRun.knowledge_base_id == knowledge_base_id,
                SyncRun.binding_id.in_(
                    select(KnowledgeSourceBinding.id).where(
                        KnowledgeSourceBinding.knowledge_base_id == knowledge_base_id,
                        KnowledgeSourceBinding.source_type == source_type,
                        KnowledgeSourceBinding.deleted_at.is_(None),
                    )
                ),
            )
        ).all()
        owners: set[str] = set()
        for row in rows:
            if external_id in seen_ids(row.checkpoint_json):
                owners.add(row.binding_id)
        return owners

    def _fail_closed_discard(self, run: SyncRun, revision_ids: list[str]) -> None:
        """Discard staged ready revisions and clear durable pending ids on the run."""

        mark_ready_revisions_failed(self._session, revision_ids)
        checkpoint = dict(run.checkpoint_json or empty_checkpoint())
        run.checkpoint_json = with_pending_revision_ids(checkpoint, [])
        self._session.flush()

    def _deactivate_missing(
        self,
        *,
        knowledge_base_id: str,
        source_type: str,
        binding_id: str,
        keep_external_ids: set[str],
    ) -> int:
        # Only documents previously mapped by *this* binding may be deactivated.
        # Same-type bindings with different space/root must not affect each other.
        missing = self._binding_known_external_ids(binding_id) - keep_external_ids
        if not missing:
            return 0
        lock_knowledge_base(self._session, knowledge_base_id)
        rows = self._session.scalars(
            select(Document)
            .where(
                Document.knowledge_base_id == knowledge_base_id,
                Document.source_type == source_type,
                Document.external_id.in_(sorted(missing)),
            )
            .execution_options(populate_existing=True)
        ).all()
        count = 0
        for document in rows:
            changed = False
            revisions = self._session.scalars(
                select(DocumentRevision)
                .where(
                    DocumentRevision.document_id == document.id,
                    DocumentRevision.status.in_(("ready", "active")),
                )
                .execution_options(populate_existing=True)
            ).all()
            for revision in revisions:
                revision.status = "inactive"
                changed = True
            if document.active_revision_id is not None:
                document.active_revision_id = None
                changed = True
            if changed:
                count += 1
        if count:
            self._session.flush()
        return count

    def _default_adapter(self, binding: KnowledgeSourceBinding) -> SourceAdapter:
        if binding.source_type != FIXTURE_SOURCE_TYPE:
            raise PermanentJobError(
                f"unsupported source_type for M3 fixture sync: {binding.source_type}"
            )
        manifest = self._fixture_root / binding.source_space_id / "manifest.json"
        if not manifest.is_file():
            raise ScopeError(f"fixture manifest missing: {manifest}")
        return FixtureRemoteAdapter.from_manifest(manifest)

    @staticmethod
    def _to_record(row: SyncRun) -> SyncRunRecord:
        return SyncRunRecord(
            id=row.id,
            knowledge_base_id=row.knowledge_base_id,
            binding_id=row.binding_id,
            job_id=row.job_id,
            status=row.status,
            cursor=row.cursor,
            checkpoint_json=row.checkpoint_json,
            started_at=row.started_at,
            finished_at=row.finished_at,
            success_count=int(row.success_count),
            skip_count=int(row.skip_count),
            fail_count=int(row.fail_count),
            error_message=row.error_message,
        )
