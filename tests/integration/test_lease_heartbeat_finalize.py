"""Integration: mid-execute lease heartbeat + finalize ownership guard."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.db.models import Job
from rag_anchor.jobs.lease import ExecutionContext
from rag_anchor.jobs.queue import claim_next_job, heartbeat_job, reclaim_expired_leases
from rag_anchor.jobs.runner import (
    JobCancelled,
    finalize_job_failure,
    finalize_job_success,
)
from rag_anchor.jobs.service import JobService

pytestmark = pytest.mark.integration


def _pending_job(session: Session) -> Job:
    record = JobService(session).enqueue_reindex_knowledge_base(
        "default", trace_id="trace-lease-test"
    )
    session.commit()
    job = session.get(Job, record.id)
    assert job is not None
    return job


def test_heartbeat_extends_lease_while_owned(db_session: Session) -> None:
    _pending_job(db_session)
    claimed = claim_next_job(
        db_session, worker_id="worker-a", lease_seconds=3, now=datetime.now(UTC)
    )
    assert claimed is not None
    db_session.commit()
    original_expiry = claimed.lease_expires_at
    assert original_expiry is not None

    # Public heartbeat path used by ExecutionContext mid-execute renewals.
    time.sleep(0.05)
    ok = heartbeat_job(
        db_session,
        job_id=claimed.id,
        worker_id="worker-a",
        lease_seconds=3,
    )
    assert ok is True
    db_session.commit()

    refreshed = db_session.get(Job, claimed.id)
    assert refreshed is not None
    db_session.refresh(refreshed)
    assert refreshed.lease_expires_at is not None
    assert refreshed.lease_expires_at > original_expiry
    assert refreshed.worker_id == "worker-a"


def test_finalize_success_skips_when_lease_reclaimed(db_session: Session) -> None:
    job = _pending_job(db_session)
    now = datetime.now(UTC)
    claimed = claim_next_job(
        db_session, worker_id="worker-a", lease_seconds=60, now=now
    )
    assert claimed is not None
    claimed.lease_expires_at = now - timedelta(seconds=1)
    db_session.commit()

    reclaimed = reclaim_expired_leases(db_session, now=now)
    assert reclaimed == 1
    db_session.commit()

    row = db_session.get(Job, job.id)
    assert row is not None
    # Simulate stale worker still trying to stamp success after reclaim.
    row.status = "pending"  # reclaim set pending; force a running foreign owner
    row.worker_id = "worker-b"
    row.status = "running"
    row.lease_expires_at = now + timedelta(seconds=60)
    db_session.commit()

    wrote = finalize_job_success(db_session, row, worker_id="worker-a")
    assert wrote is False
    db_session.refresh(row)
    assert row.status == "running"
    assert row.worker_id == "worker-b"


def test_finalize_failure_skips_when_not_owner(db_session: Session) -> None:
    _pending_job(db_session)
    now = datetime.now(UTC)
    claimed = claim_next_job(
        db_session, worker_id="worker-a", lease_seconds=60, now=now
    )
    assert claimed is not None
    db_session.commit()

    claimed.worker_id = "worker-b"
    db_session.commit()

    wrote = finalize_job_failure(
        db_session, claimed, RuntimeError("boom"), worker_id="worker-a"
    )
    assert wrote is False
    db_session.refresh(claimed)
    assert claimed.status == "running"
    assert claimed.worker_id == "worker-b"


def test_checkpoint_raises_when_cancel_requested(
    db_session: Session, session_factory: sessionmaker[Session]
) -> None:
    _pending_job(db_session)
    claimed = claim_next_job(
        db_session, worker_id="worker-a", lease_seconds=60, now=datetime.now(UTC)
    )
    assert claimed is not None
    db_session.commit()

    JobService(db_session).cancel(claimed.id)
    db_session.commit()

    ctx = ExecutionContext(
        session_factory=session_factory,
        job_id=claimed.id,
        worker_id="worker-a",
        lease_seconds=60,
    )
    with session_factory() as session:
        row = session.get(Job, claimed.id)
        assert row is not None
        with pytest.raises(JobCancelled):
            ctx.checkpoint(session)


def test_background_heartbeat_prevents_reclaim(
    db_session: Session, session_factory: sessionmaker[Session]
) -> None:
    job = _pending_job(db_session)
    claimed = claim_next_job(
        db_session, worker_id="worker-a", lease_seconds=2, now=datetime.now(UTC)
    )
    assert claimed is not None
    db_session.commit()

    ctx = ExecutionContext(
        session_factory=session_factory,
        job_id=claimed.id,
        worker_id="worker-a",
        lease_seconds=2,
    )
    ctx.start()
    try:
        time.sleep(3.2)
        count = reclaim_expired_leases(db_session, now=datetime.now(UTC))
        db_session.commit()
        assert count == 0
        row = db_session.get(Job, job.id)
        assert row is not None
        db_session.refresh(row)
        assert row.status == "running"
        assert row.worker_id == "worker-a"
    finally:
        ctx.stop()
