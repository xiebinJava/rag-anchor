"""Sync reindex job rebuilds an active index."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import create_app
from rag_anchor.config import Settings
from rag_anchor.documents.chunk_config import ChunkConfig
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.documents.models import SourceDocument
from rag_anchor.embeddings.fake import FakeEmbeddingProvider
from rag_anchor.embeddings.indexing import DefaultIndexingService
from rag_anchor.rag.readiness import clear_ready_cache

pytestmark = pytest.mark.integration


class ResponseLike(Protocol):
    status_code: int

    def json(self) -> Any: ...


class ClientLike(Protocol):
    def get(self, url: str, headers: dict[str, str] | None = None) -> ResponseLike: ...

    def post(
        self,
        url: str,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> ResponseLike: ...


def _chunk_config() -> ChunkConfig:
    return ChunkConfig(
        target_tokens=64,
        overlap_tokens=8,
        min_tokens=4,
        max_tokens=120,
    )


def _settings_for(database_url: str) -> Settings:
    cfg = _chunk_config()
    return Settings(
        database_url=database_url,
        default_knowledge_base_id="default",
        chunk_size=cfg.target_tokens,
        chunk_overlap=cfg.overlap_tokens,
        chunk_min_size=cfg.min_tokens,
        chunk_max_size=cfg.max_tokens,
        embedding_provider="fake",
        embedding_dimensions=8,
        embedding_model_key="fake-hash-v1",
        embedding_version="fake-v1",
        embedding_batch_size=4,
        answer_provider="fake",
        ready_check_ttl_seconds=0,
        jobs_sync=True,
    )


def test_reindex_job_succeeds_for_indexed_kb(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    clear_ready_cache()
    settings = _settings_for(migrated_database.database_url)
    unique = uuid4().hex[:8]
    cfg = _chunk_config()
    ingest = DefaultIngestionService.create(db_session, chunk_config=cfg)
    ingest.ingest(
        SourceDocument(
            source_type="local_file",
            external_id=f"job-{unique}.md",
            title=f"job-{unique}",
            source_url=f"file://job-{unique}.md",
            content=(
                f"# Job Reindex {unique}\n\n"
                f"Job reindex token {unique} is stored in PostgreSQL.\n"
            ),
            source_updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            metadata={"path": f"job-{unique}.md"},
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

    wipe = session_factory()
    try:
        wipe.execute(text("DELETE FROM document_previews"))
        wipe.execute(text("DELETE FROM admin_tokens"))
        wipe.execute(text("DELETE FROM admins"))
        wipe.commit()
    finally:
        wipe.close()

    app = create_app(settings=settings, session_factory=session_factory)
    client = cast(ClientLike, TestClient(app))
    bootstrap = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": f"admin-{unique}", "password": "local-admin-pass-1"},
    )
    assert bootstrap.status_code == 200, bootstrap.json()
    token = cast(str, bootstrap.json()["data"]["token"])
    headers = {"Authorization": f"Bearer {token}"}

    accepted = client.post(
        "/api/v1/admin/knowledge-bases/default/reindex",
        headers=headers,
    )
    assert accepted.status_code == 202, accepted.json()
    job_id = accepted.json()["data"]["id"]

    status = client.get(f"/api/v1/admin/jobs/{job_id}", headers=headers)
    assert status.status_code == 200
    body = status.json()["data"]
    assert body["status"] == "succeeded"
    assert body["error_message"] is None
