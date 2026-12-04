"""Integration: durable sync checkpoint resume across same job_id retry."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from rag_anchor.config import Settings
from rag_anchor.db.models import KnowledgeSourceBinding, SyncRun
from rag_anchor.jobs.service import JobService
from rag_anchor.sync.checkpoint import empty_checkpoint, merge_page
from rag_anchor.sync.service import SyncService

pytestmark = pytest.mark.integration


def test_find_resumable_run_prefers_incomplete_same_job(
    db_session: Session, migrated_database: Settings
) -> None:
    binding = KnowledgeSourceBinding(
        id=str(uuid4()),
        knowledge_base_id="default",
        source_type="fixture_remote",
        source_space_id="demo",
        source_root_id=None,
        enabled=True,
    )
    db_session.add(binding)
    db_session.flush()

    job_record = JobService(db_session).enqueue_sync_knowledge_base("default")
    job_id = job_record.id
    cp = merge_page(
        empty_checkpoint(),
        external_ids=["doc-1"],
        next_cursor="page-2",
        complete=False,
    )
    run = SyncRun(
        id=str(uuid4()),
        knowledge_base_id="default",
        binding_id=binding.id,
        job_id=job_id,
        status="failed",
        cursor="page-2",
        checkpoint_json=cp,
        started_at=datetime.now(UTC),
        finished_at=datetime.now(UTC),
        success_count=1,
        skip_count=0,
        fail_count=1,
        error_message="boom",
    )
    db_session.add(run)
    db_session.commit()

    service = SyncService(db_session, migrated_database)
    found = service._find_resumable_run(  # pyright: ignore[reportPrivateUsage]
        binding_id=binding.id, job_id=job_id
    )
    assert found is not None
    assert found.id == run.id

    other = service._find_resumable_run(  # pyright: ignore[reportPrivateUsage]
        binding_id=binding.id, job_id=str(uuid4())
    )
    assert other is None
