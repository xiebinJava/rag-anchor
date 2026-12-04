"""PostgreSQL job claim/lease helpers (no external queue broker)."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.orm import InstrumentedAttribute, Session, aliased, sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from rag_anchor.db.models import EvaluationRun, EvaluationScoring, Job, WorkerHeartbeat
from rag_anchor.jobs.cloud_sync_state import set_cloud_sync_terminal
from rag_anchor.jobs.evaluation import (
    compatible_evaluation_job,
    compatible_scoring_job,
    set_evaluation_terminal_reason,
)
from rag_anchor.jobs.models import (
    EVALUATION_JOB_KINDS,
    KIND_EVALUATE_DATASET,
    KIND_PUBLISH_DOCUMENT_INDEX,
    KIND_RECHECK_CLOUD_DOCS,
    KIND_SCORE_EVALUATION,
    KIND_SYNC_CLOUD_DOCS,
)


@contextmanager
def queue_claim_session(factory: sessionmaker[Session]) -> Generator[Session]:
    """Start a short claim transaction with fresh statement snapshots."""
    with factory() as session:
        session.connection(execution_options={"isolation_level": "READ COMMITTED"})
        yield session


def _require_read_committed(session: Session) -> None:
    if session.connection().get_isolation_level() != "READ COMMITTED":
        raise RuntimeError("Job claims require a READ COMMITTED transaction")


def _running_document_index(
    knowledge_base_id: str | InstrumentedAttribute[str],
):
    running = aliased(Job)
    return (
        select(running.id)
        .where(
            running.knowledge_base_id == knowledge_base_id,
            running.kind == KIND_PUBLISH_DOCUMENT_INDEX,
            running.status == "running",
        )
        .exists()
    )


def job_without_publication_conflict() -> ColumnElement[bool]:
    return or_(
        Job.kind != KIND_PUBLISH_DOCUMENT_INDEX,
        ~_running_document_index(Job.knowledge_base_id),
    )


def _can_claim_document_index(session: Session, job: Job) -> bool:
    if job.kind != KIND_PUBLISH_DOCUMENT_INDEX:
        return True

    # The pending job row lock alone cannot protect another pending row in
    # the same library. The scope lock lasts only through the claim commit.
    scope = f"rag-anchor:document-index:{job.knowledge_base_id}"
    locked = session.scalar(
        select(func.pg_try_advisory_xact_lock(func.hashtextextended(scope, 0)))
    )
    if not locked:
        return False
    # READ COMMITTED uses a fresh snapshot after acquiring the scope lock.
    return not session.scalar(select(_running_document_index(job.knowledge_base_id)))


def job_claim_filter(
    *,
    cloud_recheck_keys: tuple[str, ...] = (),
    cloud_sync_keys: tuple[str, ...] = (),
    evaluation_key: str | None = None,
    scoring_key: str | None = None,
) -> ColumnElement[bool]:
    if evaluation_key is not None:
        compatible = compatible_evaluation_job(evaluation_key)
        if scoring_key is not None:
            compatible = compatible | compatible_scoring_job(scoring_key)
        return compatible
    return (
        Job.kind.not_in(EVALUATION_JOB_KINDS)
        & or_(
            Job.kind != KIND_RECHECK_CLOUD_DOCS,
            Job.payload_json["approval_key"].astext.in_(cloud_recheck_keys),
        )
        & or_(
            Job.kind != KIND_SYNC_CLOUD_DOCS,
            Job.payload_json["approval_key"].astext.in_(cloud_sync_keys),
        )
    )


def claim_next_job(
    session: Session,
    *,
    worker_id: str,
    lease_seconds: int,
    cloud_recheck_keys: tuple[str, ...] = (),
    cloud_sync_keys: tuple[str, ...] = (),
    evaluation_key: str | None = None,
    scoring_key: str | None = None,
    now: datetime | None = None,
) -> Job | None:
    """Atomically claim the next pending job using SKIP LOCKED."""

    _require_read_committed(session)
    current = now or datetime.now(UTC)
    lease_until = current + timedelta(seconds=lease_seconds)
    compatible = job_claim_filter(
        cloud_recheck_keys=cloud_recheck_keys,
        cloud_sync_keys=cloud_sync_keys,
        evaluation_key=evaluation_key,
        scoring_key=scoring_key,
    )
    skipped_libraries: set[str] = set()
    while True:
        job_id = session.scalar(
            select(Job.id)
            .where(
                Job.status == "pending",
                or_(Job.run_after.is_(None), Job.run_after <= current),
                compatible,
                job_without_publication_conflict(),
                or_(
                    Job.kind != KIND_PUBLISH_DOCUMENT_INDEX,
                    Job.knowledge_base_id.not_in(skipped_libraries),
                ),
            )
            .order_by(Job.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job_id is None:
            return None
        job = session.get(Job, job_id)
        if job is None:
            return None
        if _can_claim_document_index(session, job):
            break
        skipped_libraries.add(job.knowledge_base_id)
    job.status = "running"
    job.attempt = int(job.attempt) + 1
    job.worker_id = worker_id
    if job.started_at is None:
        job.started_at = current
    job.lease_expires_at = lease_until
    job.error_message = None
    if job.kind == KIND_EVALUATE_DATASET:
        session.execute(
            update(EvaluationRun)
            .where(EvaluationRun.job_id == job.id)
            .values(missing_worker_since=None)
        )
    elif job.kind == KIND_SCORE_EVALUATION:
        session.execute(
            update(EvaluationScoring)
            .where(EvaluationScoring.job_id == job.id)
            .values(missing_worker_since=None)
        )
    session.flush()
    return job


def heartbeat_job(
    session: Session,
    *,
    job_id: str,
    worker_id: str,
    lease_seconds: int,
    now: datetime | None = None,
    expected_attempt: int | None = None,
) -> bool:
    """Extend the lease atomically for the current live claim."""
    job = session.get(Job, job_id, with_for_update=True, populate_existing=True)
    current = now or datetime.now(UTC)
    if job is None or job.status != "running" or job.worker_id != worker_id:
        return False
    if expected_attempt is not None and (
        job.attempt != expected_attempt
        or job.lease_expires_at is None
        or job.lease_expires_at <= current
    ):
        return False
    job.lease_expires_at = current + timedelta(seconds=lease_seconds)
    session.flush()
    return True


def reclaim_expired_leases(
    session: Session,
    *,
    now: datetime | None = None,
) -> int:
    """Return expired running jobs to pending, or fail when attempts are exhausted."""

    current = now or datetime.now(UTC)
    rows = session.scalars(
        select(Job)
        .where(
            Job.status == "running",
            Job.lease_expires_at.is_not(None),
            Job.lease_expires_at < current,
        )
        .with_for_update(skip_locked=True)
    ).all()
    reclaimed = 0
    for job in rows:
        if job.cancel_requested_at is not None:
            job.status = "cancelled"
            job.finished_at = current
            job.worker_id = None
            job.lease_expires_at = None
            set_evaluation_terminal_reason(session, job, "cancelled")
        elif job.attempt >= job.max_attempts:
            job.status = "failed"
            job.finished_at = current
            job.error_message = "lease_expired"
            job.worker_id = None
            job.lease_expires_at = None
            set_evaluation_terminal_reason(session, job, "evaluation_lease_expired")
        else:
            job.status = "pending"
            job.worker_id = None
            job.lease_expires_at = None
            job.run_after = current + timedelta(seconds=1)
            job.error_message = "lease_expired_requeued"
        set_cloud_sync_terminal(session, job)
        reclaimed += 1
    if reclaimed:
        session.flush()
    return reclaimed


def touch_worker_heartbeat(
    session: Session,
    *,
    worker_id: str,
    meta: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> None:
    """Upsert the worker heartbeat row used by ops readiness views."""

    current = now or datetime.now(UTC)
    row = session.get(WorkerHeartbeat, worker_id)
    if row is None:
        session.add(
            WorkerHeartbeat(worker_id=worker_id, updated_at=current, meta_json=meta)
        )
    else:
        row.updated_at = current
        row.meta_json = meta
    session.flush()


def claim_job_by_id(
    session: Session,
    job_id: str,
    *,
    worker_id: str,
    lease_seconds: int,
    now: datetime | None = None,
) -> Job | None:
    """Claim a specific pending job if still available (test/sync helper)."""

    _require_read_committed(session)
    current = now or datetime.now(UTC)
    lease_until = current + timedelta(seconds=lease_seconds)
    row = session.execute(
        text(
            """
            SELECT id
            FROM jobs
            WHERE id = :job_id
              AND status = 'pending'
              AND kind NOT IN (:evaluation_kind, :scoring_kind)
              AND (run_after IS NULL OR run_after <= :now)
            FOR UPDATE SKIP LOCKED
            """
        ),
        {
            "job_id": job_id,
            "now": current,
            "evaluation_kind": KIND_EVALUATE_DATASET,
            "scoring_kind": KIND_SCORE_EVALUATION,
        },
    ).first()
    if row is None:
        return None
    job = session.get(Job, job_id)
    if job is None or not _can_claim_document_index(session, job):
        return None
    job.status = "running"
    job.attempt = int(job.attempt) + 1
    job.worker_id = worker_id
    if job.started_at is None:
        job.started_at = current
    job.lease_expires_at = lease_until
    job.error_message = None
    session.flush()
    return job
