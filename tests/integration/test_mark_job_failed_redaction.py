"""mark_job_failed must persist redacted IndexingError summaries only."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from rag_anchor.db.models import Job
from rag_anchor.embeddings.indexing import IndexingError
from rag_anchor.jobs.runner import mark_job_failed

pytestmark = pytest.mark.integration


def test_mark_job_failed_uses_redacted_indexing_error(
    db_session: Session,
) -> None:
    job = Job(
        id=str(uuid4()),
        kind="reindex_knowledge_base",
        status="running",
        knowledge_base_id="default",
        document_id=None,
        attempt=1,
        max_attempts=3,
        worker_id="w1",
    )
    db_session.add(job)
    db_session.commit()

    now = datetime(2026, 11, 4, 12, 0, 0, tzinfo=UTC)
    exc = IndexingError(
        "embed failed postgresql+psycopg://rag:secret@localhost/db password=leak"
    )
    mark_job_failed(db_session, job, exc, now=now)
    db_session.commit()

    refreshed = db_session.get(Job, job.id)
    assert refreshed is not None
    assert refreshed.status == "failed"
    assert refreshed.error_message is not None
    assert "IndexingError" in refreshed.error_message
    assert "secret" not in refreshed.error_message
    assert "postgresql" not in refreshed.error_message
    assert "leak" not in refreshed.error_message
    assert refreshed.error_message == "IndexingError"
