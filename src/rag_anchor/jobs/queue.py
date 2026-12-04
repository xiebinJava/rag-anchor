"""PostgreSQL job claim/lease helpers (no external queue broker)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from rag_anchor.db.models import Job, WorkerHeartbeat


def claim_next_job(
    session: Session,
    *,
    worker_id: str,
    lease_seconds: int,
    now: datetime | None = None,
) -> Job | None:
    """Atomically claim the next pending job using SKIP LOCKED."""

    current = now or datetime.now(UTC)
    lease_until = current + timedelta(seconds=lease_seconds)
    row = session.execute(
        text(
            """
            SELECT id
            FROM jobs
            WHERE status = 'pending'
              AND (run_after IS NULL OR run_after <= :now)
            ORDER BY created_at
            FOR UPDATE SKIP LOCKED
            LIMIT 1
            """
        ),
        {"now": current},
    ).first()
    if row is None:
        return None
    job_id = str(row[0])
    job = session.get(Job, job_id)
    if job is None:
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


def heartbeat_job(
    session: Session,
    *,
    job_id: str,
    worker_id: str,
    lease_seconds: int,
    now: datetime | None = None,
) -> bool:
    """Extend the lease for a job still owned by this worker."""

    current = now or datetime.now(UTC)
    job = session.get(Job, job_id)
    if job is None or job.status != "running" or job.worker_id != worker_id:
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
        elif job.attempt >= job.max_attempts:
            job.status = "failed"
            job.finished_at = current
            job.error_message = "lease_expired"
            job.worker_id = None
            job.lease_expires_at = None
        else:
            job.status = "pending"
            job.worker_id = None
            job.lease_expires_at = None
            job.run_after = current + timedelta(seconds=1)
            job.error_message = "lease_expired_requeued"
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

    current = now or datetime.now(UTC)
    lease_until = current + timedelta(seconds=lease_seconds)
    row = session.execute(
        text(
            """
            SELECT id
            FROM jobs
            WHERE id = :job_id
              AND status = 'pending'
              AND (run_after IS NULL OR run_after <= :now)
            FOR UPDATE SKIP LOCKED
            """
        ),
        {"job_id": job_id, "now": current},
    ).first()
    if row is None:
        return None
    job = session.get(Job, job_id)
    if job is None:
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
