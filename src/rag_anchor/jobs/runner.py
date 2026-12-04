"""Execute a claimed job by kind (shared by sync executor and worker)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy.orm import Session

from rag_anchor import __version__
from rag_anchor.api.errors import redacted_exception_summary
from rag_anchor.config import Settings
from rag_anchor.db.models import Job
from rag_anchor.embeddings.indexing import DefaultIndexingService, IndexingError
from rag_anchor.jobs.cloud_recheck import run_cloud_recheck
from rag_anchor.jobs.cloud_sync_state import set_cloud_sync_terminal
from rag_anchor.jobs.lease import JobLeaseLost, verify_ownership_or_skip
from rag_anchor.jobs.models import (
    KIND_PARSE_DOCUMENT_IMPORT,
    KIND_PUBLISH_DOCUMENT_INDEX,
    KIND_RECHECK_CLOUD_DOCS,
    KIND_REINDEX_DOCUMENT,
    KIND_REINDEX_KB,
    KIND_SYNC_CLOUD_DOCS,
    KIND_SYNC_KB,
)
from rag_anchor.jobs.retry import compute_run_after, should_retry
from rag_anchor.observability import metrics as obs_metrics
from rag_anchor.observability.trace import log_extra, trace_scope
from rag_anchor.rag.readiness import clear_ready_cache
from rag_anchor.sources.cloud_docs import CloudSourceError
from rag_anchor.sync.service import SyncService
from rag_anchor.uploads.binary import BinaryParseError
from rag_anchor.uploads.imports import run_document_import
from rag_anchor.uploads.pdf_ocr import OcrError, OcrUnavailable

if TYPE_CHECKING:
    from rag_anchor.jobs.lease import ExecutionContext

logger = logging.getLogger("rag_anchor.jobs")


def execute_job(
    session: Session,
    job: Job,
    settings: Settings,
    *,
    execution: ExecutionContext | None = None,
) -> None:
    """Run the job body. Caller owns transaction boundaries and final status."""

    payload = job.payload_json if isinstance(job.payload_json, dict) else {}
    raw_trace = payload.get("trace_id")
    trace_id = (
        (
            str(raw_trace).strip()
            if isinstance(raw_trace, str) and raw_trace.strip()
            else (execution.trace_id if execution is not None else None)
        )
        or job.id
        or uuid4().hex
    )

    with trace_scope(trace_id):
        logger.info(
            "job_execute_start",
            extra=log_extra(
                job_id=job.id,
                kind=job.kind,
                knowledge_base_id=job.knowledge_base_id,
                attempt=job.attempt,
                worker_id=job.worker_id,
            ),
        )
        if execution is not None:
            execution.checkpoint(session)
        elif job.cancel_requested_at is not None:
            raise JobCancelled()
        if job.kind in {
            KIND_REINDEX_KB,
            KIND_REINDEX_DOCUMENT,
            KIND_PUBLISH_DOCUMENT_INDEX,
        }:
            _run_reindex(session, job, settings, execution=execution)
            return
        if job.kind == KIND_SYNC_KB:
            SyncService(session, settings).run_knowledge_base(
                job.knowledge_base_id,
                job_id=job.id,
                execution=execution,
            )
            return
        if job.kind == KIND_PARSE_DOCUMENT_IMPORT:
            run_document_import(session, job, settings, execution)
            return
        if job.kind == KIND_SYNC_CLOUD_DOCS:
            from rag_anchor.jobs.cloud_sync_execution import run_cloud_sync

            run_cloud_sync(session, job, settings, execution)
            return
        if job.kind == KIND_RECHECK_CLOUD_DOCS:
            run_cloud_recheck(session, job, settings, execution)
            return
        raise ValueError(f"unsupported job kind: {job.kind}")


class JobCancelled(Exception):
    """Raised when a running job observes cancel_requested_at."""


def _run_reindex(
    session: Session,
    job: Job,
    settings: Settings,
    *,
    execution: ExecutionContext | None = None,
) -> None:
    indexing = DefaultIndexingService.create(session, settings=settings)

    def _on_batch() -> None:
        if execution is not None:
            execution.checkpoint(session)

    def _before_publish() -> None:
        if execution is not None:
            # Publication and the job's outcome must commit under the same
            # claim. A later cancellation observes the committed job.
            execution.lock_publication(session)

    payload = job.payload_json or {}
    reparse_id = payload.get("reparse_id")
    target_revision_id = None
    document_id = None
    if job.kind == KIND_PUBLISH_DOCUMENT_INDEX:
        document_id = job.document_id
        if document_id is None:
            raise IndexingError("target document is no longer available")
        target_revision_id = payload.get("target_revision_id")
    result = indexing.build_index(
        job.knowledge_base_id,
        progress_callback=_on_batch,
        before_publish=_before_publish,
        reparse_id=reparse_id if isinstance(reparse_id, str) else None,
        document_id=document_id,
        target_revision_id=target_revision_id
        if isinstance(target_revision_id, str)
        else None,
    )
    job.result_json = {
        "document_count": int(result.document_count),
        "chunk_count": int(result.chunk_count),
        "embedding_count": int(result.embedding_count),
        "indexed_chunks": int(result.chunk_count),
        "revision_count": int(result.document_count),
        "index_version_id": result.index_version_id,
        "embedding_version": result.embedding_version,
    }
    session.flush()
    clear_ready_cache()


def _job_duration_ms(job: Job, *, now: datetime) -> float | None:
    started = job.started_at
    if started is None:
        return None
    start = started if started.tzinfo is not None else started.replace(tzinfo=UTC)
    return round((now - start).total_seconds() * 1000.0, 3)


def _job_result_summary(job: Job) -> dict[str, object]:
    """Compact result counts suitable for structured finalize logs."""

    summary: dict[str, object] = {
        "status": job.status,
        "kind": job.kind,
        "attempt": int(job.attempt),
        "max_attempts": int(job.max_attempts),
    }
    if job.document_id is not None:
        summary["document_id"] = job.document_id
    payload = job.result_json if isinstance(job.result_json, dict) else None
    if payload:
        summary["result"] = {
            key: payload[key]
            for key in (
                "success_count",
                "skip_count",
                "fail_count",
                "indexed_chunks",
                "revision_count",
                "document_count",
                "chunk_count",
                "embedding_count",
                "index_version_id",
            )
            if key in payload
        } or dict(payload)
    return summary


def _job_terminal_log_fields(
    job: Job,
    *,
    now: datetime,
    error: str | None = None,
    retryable: bool | None = None,
    run_after: str | None = None,
) -> dict[str, object]:
    fields: dict[str, object] = {
        "job_id": job.id,
        "kind": job.kind,
        "knowledge_base_id": job.knowledge_base_id,
        "attempt": job.attempt,
        "duration_ms": _job_duration_ms(job, now=now),
        "version": __version__,
        "result_summary": _job_result_summary(job),
    }
    if error is not None:
        fields["error"] = error
    if retryable is not None:
        fields["retryable"] = retryable
    if run_after is not None:
        fields["run_after"] = run_after
    return fields


def mark_job_succeeded(
    session: Session, job: Job, *, now: datetime | None = None
) -> None:
    current = now or datetime.now(UTC)
    job.status = "succeeded"
    job.finished_at = current
    job.error_message = None
    job.lease_expires_at = None
    job.worker_id = None
    session.flush()
    obs_metrics.incr("job_succeeded")
    logger.info(
        "job_succeeded",
        extra=log_extra(**_job_terminal_log_fields(job, now=current)),
    )


def mark_job_cancelled(
    session: Session, job: Job, *, now: datetime | None = None
) -> None:
    current = now or datetime.now(UTC)
    job.status = "cancelled"
    job.finished_at = current
    job.lease_expires_at = None
    job.worker_id = None
    set_cloud_sync_terminal(session, job)
    session.flush()
    obs_metrics.incr("job_cancelled")
    logger.info(
        "job_cancelled",
        extra=log_extra(**_job_terminal_log_fields(job, now=current)),
    )


def mark_job_for_retry(
    session: Session,
    job: Job,
    exc: BaseException,
    *,
    now: datetime | None = None,
) -> None:
    current = now or datetime.now(UTC)
    message = redacted_exception_summary(exc)
    job.status = "pending"
    job.worker_id = None
    job.lease_expires_at = None
    run_after = compute_run_after(int(job.attempt), now=current)
    if isinstance(exc, CloudSourceError) and exc.retry_after is not None:
        run_after = max(run_after, exc.retry_after)
    job.run_after = run_after
    job.error_message = message
    session.flush()
    obs_metrics.incr("job_retry_scheduled")
    logger.warning(
        "job_retry_scheduled",
        extra=log_extra(
            **_job_terminal_log_fields(
                job,
                now=current,
                error=message,
                retryable=True,
                run_after=run_after.isoformat(),
            )
        ),
    )


def mark_job_failed(
    session: Session,
    job: Job,
    exc: BaseException,
    *,
    now: datetime | None = None,
) -> None:
    current = now or datetime.now(UTC)
    # Always use the redacted summary — never overwrite with str(exc), which
    # could leak URLs, DSNs, or source payloads into job.error_message / logs.
    message = redacted_exception_summary(exc)
    job.status = "failed"
    job.finished_at = current
    job.error_message = message
    job.lease_expires_at = None
    job.worker_id = None
    set_cloud_sync_terminal(session, job)
    session.flush()
    obs_metrics.incr("job_failed")
    logger.warning(
        "job_failed",
        extra=log_extra(
            **_job_terminal_log_fields(
                job,
                now=current,
                error=message,
                retryable=False,
            )
        ),
    )


def finalize_job_failure(
    session: Session,
    job: Job,
    exc: BaseException,
    *,
    worker_id: str | None = None,
    expected_attempt: int | None = None,
    now: datetime | None = None,
) -> bool:
    """Cancel, retry, or fail based on exception class and attempt budget.

    When ``worker_id`` is set, verifies ownership first. Returns False when the
    terminal write was skipped because the lease was lost.
    """

    if isinstance(exc, JobLeaseLost):
        logger.warning(
            "job_finalize_failure_skipped_lease_lost",
            extra=log_extra(job_id=job.id, worker_id=worker_id),
        )
        return False
    if not verify_ownership_or_skip(
        session,
        job,
        worker_id,
        action="finalize_failure",
        expected_attempt=expected_attempt,
        now=now,
    ):
        return False
    if isinstance(exc, JobCancelled) or job.cancel_requested_at is not None:
        mark_job_cancelled(session, job, now=now)
        return True
    if should_retry(exc, attempt=int(job.attempt), max_attempts=int(job.max_attempts)):
        mark_job_for_retry(session, job, exc, now=now)
        return True
    if isinstance(exc, (BinaryParseError, CloudSourceError, OcrError, OcrUnavailable)):
        job.result_json = {"failure_reason": exc.reason}
    mark_job_failed(session, job, exc, now=now)
    return True


def finalize_job_success(
    session: Session,
    job: Job,
    *,
    worker_id: str | None = None,
    expected_attempt: int | None = None,
    execution: ExecutionContext | None = None,
    now: datetime | None = None,
) -> bool:
    """Mark succeeded unless cancel was requested or ownership was lost.

    Returns False when the terminal write was skipped (lost lease / ownership).
    """

    # Reclaim and cancellation cannot take the job row while this transaction
    # holds the publication lock. The clock can advance without losing it.
    locked = execution is not None and execution.holds_publication_lock(session, job)
    if not locked and not verify_ownership_or_skip(
        session,
        job,
        worker_id,
        action="finalize_success",
        expected_attempt=expected_attempt,
        now=now,
    ):
        return False
    if job.cancel_requested_at is not None:
        mark_job_cancelled(session, job, now=now)
        return True
    mark_job_succeeded(session, job, now=now)
    return True
