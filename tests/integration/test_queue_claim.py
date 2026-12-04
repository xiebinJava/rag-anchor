"""Claim/lease concurrency tests against PostgreSQL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.config import Settings
from rag_anchor.db.models import Job, KnowledgeBase
from rag_anchor.jobs.queue import (
    claim_job_by_id,
    claim_next_job,
    queue_claim_session,
    reclaim_expired_leases,
)

pytestmark = pytest.mark.integration


def _pending_job(
    session: Session, kb_id: str = "default", *, kind: str = "reindex_knowledge_base"
) -> Job:
    job = Job(
        id=str(uuid4()),
        kind=kind,
        status="pending",
        knowledge_base_id=kb_id,
        document_id=None,
        attempt=0,
        max_attempts=3,
    )
    session.add(job)
    session.commit()
    return job


def test_two_sessions_cannot_double_claim_same_pending_job(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    _ = migrated_database
    job = _pending_job(db_session)

    s1 = session_factory()
    s2 = session_factory()
    try:
        c1 = claim_next_job(s1, worker_id="worker-a", lease_seconds=60)
        s1.commit()
        c2 = claim_next_job(s2, worker_id="worker-b", lease_seconds=60)
        s2.commit()
    finally:
        s1.close()
        s2.close()

    assert c1 is not None
    assert c1.id == job.id
    assert c1.worker_id == "worker-a"
    assert c1.status == "running"
    assert c1.attempt == 1
    assert c2 is None


def test_reclaim_expired_lease_returns_job_to_pending(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    _ = migrated_database
    job = _pending_job(db_session)
    now = datetime.now(UTC)
    with session_factory() as session:
        claimed = claim_next_job(
            session, worker_id="worker-a", lease_seconds=60, now=now
        )
        assert claimed is not None
        claimed.lease_expires_at = now - timedelta(seconds=1)
        session.commit()

    with session_factory() as session:
        count = reclaim_expired_leases(session, now=now)
        session.commit()
        assert count == 1
        row = session.get(Job, job.id)
        assert row is not None
        assert row.status == "pending"
        assert row.worker_id is None


def test_document_index_claims_serialize_per_library_before_and_after_commit(
    db_session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    db_session.add(KnowledgeBase(id="second", name="Second library"))
    db_session.commit()
    first = _pending_job(db_session, kind="publish_document_index")
    second = _pending_job(db_session, kind="publish_document_index")
    other = _pending_job(db_session, "second", kind="publish_document_index")
    with session_factory() as s1, session_factory() as s2:
        claimed = claim_next_job(s1, worker_id="worker-a", lease_seconds=60)
        assert claimed is not None
        assert claimed.id == first.id
        assert (
            claim_job_by_id(s2, second.id, worker_id="worker-b", lease_seconds=60)
            is None
        )
        s2.rollback()

        claimed_other = claim_next_job(s2, worker_id="worker-b", lease_seconds=60)
        assert claimed_other is not None
        assert claimed_other.id == other.id
        s2.commit()
        s1.commit()
        assert claim_next_job(s2, worker_id="worker-b", lease_seconds=60) is None
        pending = s2.get(Job, second.id)
        assert pending is not None and pending.attempt == 0


@pytest.mark.parametrize("by_id", (True, False))
def test_queue_claim_rejects_a_repeatable_read_snapshot(
    db_session: Session, engine: Engine, by_id: bool
) -> None:
    job = _pending_job(db_session, kind="publish_document_index")
    with Session(
        engine.execution_options(isolation_level="REPEATABLE READ")
    ) as session:
        assert session.get(Job, job.id) is not None
        with pytest.raises(RuntimeError, match="READ COMMITTED"):
            if by_id:
                claim_job_by_id(
                    session, job.id, worker_id="old-snapshot", lease_seconds=60
                )
            else:
                claim_next_job(session, worker_id="old-snapshot", lease_seconds=60)
        session.rollback()
    db_session.refresh(job)
    assert job.status == "pending"


def test_managed_claim_pins_read_committed_with_repeatable_read_default(
    db_session: Session, engine: Engine
) -> None:
    job = _pending_job(db_session, kind="publish_document_index")
    repeatable_read = sessionmaker(
        bind=engine.execution_options(isolation_level="REPEATABLE READ")
    )
    with queue_claim_session(repeatable_read) as session:
        claimed = claim_next_job(session, worker_id="managed", lease_seconds=60)
        assert claimed is not None and claimed.id == job.id
        session.commit()

    with repeatable_read() as session:
        assert session.connection().get_isolation_level() == "REPEATABLE READ"
