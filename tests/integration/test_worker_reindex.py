"""Worker run_once executes a pending reindex job."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.config import Settings
from rag_anchor.documents.chunk_config import ChunkConfig
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.documents.models import SourceDocument
from rag_anchor.embeddings.fake import FakeEmbeddingProvider
from rag_anchor.embeddings.indexing import DefaultIndexingService
from rag_anchor.jobs.service import JobService
from rag_anchor.jobs.worker import JobWorker
from rag_anchor.rag.readiness import clear_ready_cache

pytestmark = pytest.mark.integration


def _chunk_config() -> ChunkConfig:
    return ChunkConfig(
        target_tokens=64,
        overlap_tokens=8,
        min_tokens=4,
        max_tokens=120,
    )


def test_worker_run_once_completes_reindex_job(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    clear_ready_cache()
    settings = Settings(
        database_url=migrated_database.database_url,
        default_knowledge_base_id="default",
        chunk_size=64,
        chunk_overlap=8,
        chunk_min_size=4,
        chunk_max_size=120,
        embedding_provider="fake",
        embedding_dimensions=8,
        embedding_model_key="fake-hash-v1",
        embedding_version="fake-v1",
        embedding_batch_size=4,
        answer_provider="fake",
        ready_check_ttl_seconds=0,
        jobs_sync=False,
        job_lease_seconds=60,
        job_poll_interval_ms=100,
    )
    unique = uuid4().hex[:8]
    cfg = _chunk_config()
    ingest = DefaultIngestionService.create(db_session, chunk_config=cfg)
    ingest.ingest(
        SourceDocument(
            source_type="local_file",
            external_id=f"worker-{unique}.md",
            title=f"worker-{unique}",
            source_url=f"file://worker-{unique}.md",
            content=(
                f"# Worker Reindex {unique}\n\n"
                f"Worker token {unique} is stored in PostgreSQL.\n"
            ),
            source_updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            metadata={"path": f"worker-{unique}.md"},
        ),
        "default",
    )
    db_session.commit()
    indexing = DefaultIndexingService.create(
        db_session,
        settings=settings,
        provider=FakeEmbeddingProvider(dimensions=8),
    )
    assert indexing.build_index("default").published is True
    db_session.commit()

    job = JobService(db_session).enqueue_reindex_knowledge_base("default")
    db_session.commit()

    worker = JobWorker(
        session_factory=session_factory,
        settings=settings,
        worker_id=f"test-worker-{unique}",
        lease_seconds=60,
        poll_interval_seconds=0.01,
    )
    assert worker.run_once() is True
    assert worker.run_once() is False

    refreshed = JobService(db_session).get(job.id)
    assert refreshed.status == "succeeded"
    assert refreshed.error_message is None
