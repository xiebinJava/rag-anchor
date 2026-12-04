"""Unit-ish state transitions for cancel and retry helpers (no HTTP)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.api.exceptions import ConflictError
from rag_anchor.config import Settings
from rag_anchor.db.models import Job
from rag_anchor.jobs.queue import claim_next_job, reclaim_expired_leases
from rag_anchor.jobs.retry import RetryableJobError
from rag_anchor.jobs.runner import mark_job_cancelled, mark_job_for_retry
from rag_anchor.jobs.service import JobService

pytestmark = pytest.mark.integration


def _job(
    session: Session,
    *,
    status: str = "pending",
    attempt: int = 0,
    max_attempts: int = 3,
) -> Job:
    job = Job(
        id=str(uuid4()),
        kind="reindex_knowledge_base",
        status=status,
        knowledge_base_id="default",
        document_id=None,
        attempt=attempt,
        max_attempts=max_attempts,
    )
    session.add(job)
    session.commit()
    return job


def test_cancel_pending_marks_cancelled(db_session: Session) -> None:
    job = _job(db_session, status="pending")
    record = JobService(db_session).cancel(job.id)
    db_session.commit()
    assert record.status == "cancelled"
    assert record.finished_at is not None
    refreshed = db_session.get(Job, job.id)
    assert refreshed is not None
    assert refreshed.status == "cancelled"


def test_cancel_running_sets_cancel_requested(db_session: Session) -> None:
    job = _job(db_session, status="running", attempt=1)
    record = JobService(db_session).cancel(job.id)
    db_session.commit()
    assert record.status == "running"
    refreshed = db_session.get(Job, job.id)
    assert refreshed is not None
    assert refreshed.cancel_requested_at is not None
    assert refreshed.status == "running"


def test_cancel_terminal_raises_conflict(db_session: Session) -> None:
    job = _job(db_session, status="succeeded")
    with pytest.raises(ConflictError):
        JobService(db_session).cancel(job.id)


def test_mark_job_for_retry_returns_to_pending(db_session: Session) -> None:
    now = datetime(2026, 11, 4, 12, 0, 0, tzinfo=UTC)
    job = _job(db_session, status="running", attempt=1)
    job.worker_id = "w1"
    job.lease_expires_at = now + timedelta(seconds=30)
    db_session.commit()

    mark_job_for_retry(db_session, job, RetryableJobError("flaky"), now=now)
    db_session.commit()
    refreshed = db_session.get(Job, job.id)
    assert refreshed is not None
    assert refreshed.status == "pending"
    assert refreshed.worker_id is None
    assert refreshed.lease_expires_at is None
    assert refreshed.run_after == now + timedelta(seconds=5)
    assert refreshed.error_message


def test_reclaim_with_cancel_requested_cancels(db_session: Session) -> None:
    now = datetime.now(UTC)
    job = _job(db_session, status="running", attempt=1)
    job.worker_id = "w1"
    job.lease_expires_at = now - timedelta(seconds=1)
    job.cancel_requested_at = now - timedelta(seconds=2)
    db_session.commit()

    count = reclaim_expired_leases(db_session, now=now)
    db_session.commit()
    assert count == 1
    refreshed = db_session.get(Job, job.id)
    assert refreshed is not None
    assert refreshed.status == "cancelled"
    assert refreshed.finished_at is not None


def test_reclaim_exhausted_attempts_fails(db_session: Session) -> None:
    now = datetime.now(UTC)
    job = _job(db_session, status="running", attempt=3, max_attempts=3)
    job.worker_id = "w1"
    job.lease_expires_at = now - timedelta(seconds=1)
    db_session.commit()

    count = reclaim_expired_leases(db_session, now=now)
    db_session.commit()
    assert count == 1
    refreshed = db_session.get(Job, job.id)
    assert refreshed is not None
    assert refreshed.status == "failed"
    assert refreshed.error_message == "lease_expired"


def test_mark_job_cancelled_helper(db_session: Session) -> None:
    now = datetime.now(UTC)
    job = _job(db_session, status="running", attempt=1)
    mark_job_cancelled(db_session, job, now=now)
    db_session.commit()
    refreshed = db_session.get(Job, job.id)
    assert refreshed is not None
    assert refreshed.status == "cancelled"
    assert refreshed.finished_at == now


def test_cancel_after_claim_preserves_worker_ownership(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    """Cancel must not stomp a claimed running job or clear its lease/worker."""

    _ = migrated_database
    job = _job(db_session, status="pending")
    with session_factory() as claim_session:
        claimed = claim_next_job(
            claim_session, worker_id="worker-race", lease_seconds=60
        )
        claim_session.commit()
        assert claimed is not None
        assert claimed.id == job.id
        assert claimed.status == "running"
        assert claimed.worker_id == "worker-race"
        lease = claimed.lease_expires_at

    with session_factory() as cancel_session:
        record = JobService(cancel_session).cancel(job.id)
        cancel_session.commit()
        assert record.status == "running"
        assert record.cancel_requested_at is not None

    refreshed = db_session.get(Job, job.id)
    db_session.refresh(refreshed)
    assert refreshed is not None
    assert refreshed.status == "running"
    assert refreshed.worker_id == "worker-race"
    assert refreshed.lease_expires_at == lease
    assert refreshed.cancel_requested_at is not None


def test_cancel_pending_under_row_lock_wins_over_claim(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    """Once cancel commits pending→cancelled, claim must not take the job."""

    _ = migrated_database
    job = _job(db_session, status="pending")
    with session_factory() as cancel_session:
        record = JobService(cancel_session).cancel(job.id)
        cancel_session.commit()
        assert record.status == "cancelled"

    with session_factory() as claim_session:
        claimed = claim_next_job(
            claim_session, worker_id="worker-late", lease_seconds=60
        )
        claim_session.commit()
        assert claimed is None

    refreshed = db_session.get(Job, job.id)
    db_session.refresh(refreshed)
    assert refreshed is not None
    assert refreshed.status == "cancelled"
    assert refreshed.worker_id is None
    assert refreshed.lease_expires_at is None


def test_cancel_blocks_until_uncommitted_claim_finishes(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    """FOR UPDATE: cancel waits for claim lock, then sees running."""

    import threading
    import time

    _ = migrated_database
    job = _job(db_session, status="pending")
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []
    cancel_result: list[str] = []

    def claim_hold() -> None:
        session = session_factory()
        try:
            claimed = claim_next_job(session, worker_id="worker-hold", lease_seconds=60)
            assert claimed is not None
            session.flush()
            barrier.wait(timeout=5.0)
            # Hold the lock briefly so cancel's FOR UPDATE must wait.
            time.sleep(0.25)
            session.commit()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
            try:
                barrier.abort()
            except Exception:  # noqa: BLE001
                pass
            session.rollback()
        finally:
            session.close()

    def cancel_after_claim_locked() -> None:
        session = session_factory()
        try:
            barrier.wait(timeout=5.0)
            record = JobService(session).cancel(job.id)
            session.commit()
            cancel_result.append(record.status)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
            session.rollback()
        finally:
            session.close()

    t_claim = threading.Thread(target=claim_hold)
    t_cancel = threading.Thread(target=cancel_after_claim_locked)
    t_claim.start()
    t_cancel.start()
    t_claim.join(timeout=15.0)
    t_cancel.join(timeout=15.0)
    assert not t_claim.is_alive()
    assert not t_cancel.is_alive()
    assert errors == [], errors
    assert cancel_result == ["running"]

    refreshed = db_session.get(Job, job.id)
    db_session.refresh(refreshed)
    assert refreshed is not None
    assert refreshed.status == "running"
    assert refreshed.worker_id == "worker-hold"
    assert refreshed.cancel_requested_at is not None
