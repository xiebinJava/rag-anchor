"""Deactivating a document removes it from live retrieval."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Protocol, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.admin.service import AdminCatalogService
from rag_anchor.app import create_app
from rag_anchor.config import Settings
from rag_anchor.documents.chunk_config import ChunkConfig
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.documents.models import ReadyRevisionResult, SourceDocument
from rag_anchor.embeddings.fake import FakeEmbeddingProvider
from rag_anchor.embeddings.indexing import (
    DefaultIndexingService,
    StaleIndexSnapshotError,
)
from rag_anchor.embeddings.provider import EmbeddingProviderError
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


def _settings_for(chunk_config: ChunkConfig, database_url: str) -> Settings:
    return Settings(
        database_url=database_url,
        default_knowledge_base_id="default",
        chunk_size=chunk_config.target_tokens,
        chunk_overlap=chunk_config.overlap_tokens,
        chunk_min_size=chunk_config.min_tokens,
        chunk_max_size=chunk_config.max_tokens,
        embedding_provider="fake",
        embedding_dimensions=8,
        embedding_model_key="fake-hash-v1",
        embedding_version="fake-v1",
        embedding_batch_size=4,
        answer_provider="fake",
        ready_check_ttl_seconds=0,
    )


def test_deactivate_document_excludes_from_query(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    clear_ready_cache()
    cfg = _chunk_config()
    settings = _settings_for(cfg, migrated_database.database_url)
    unique = uuid4().hex[:8]
    content = (
        f"# Deactivate Probe {unique}\n\n"
        f"Zebra quarantine token {unique} lives only in this document.\n"
    )
    ingest = DefaultIngestionService.create(db_session, chunk_config=cfg)
    result = ingest.ingest(
        SourceDocument(
            source_type="local_file",
            external_id=f"deactivate-{unique}.md",
            title=f"deactivate-{unique}",
            source_url=f"file://deactivate-{unique}.md",
            content=content,
            source_updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            metadata={"path": f"deactivate-{unique}.md"},
        ),
        "default",
    )
    db_session.commit()
    document_id = result.document_id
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

    before = client.post(
        "/api/v1/query",
        json={"question": f"Where does zebra quarantine token {unique} live?"},
    )
    assert before.status_code == 200
    assert before.json()["data"]["no_answer"] is False

    deactivated = client.post(
        f"/api/v1/admin/documents/{document_id}/deactivate",
        headers=headers,
    )
    assert deactivated.status_code == 200, deactivated.json()
    assert deactivated.json()["data"]["active_revision_id"] is None

    clear_ready_cache()
    after = client.post(
        "/api/v1/query",
        json={"question": f"Where does zebra quarantine token {unique} live?"},
    )
    assert after.status_code == 200
    assert after.json()["data"]["no_answer"] is True


@pytest.mark.parametrize(
    "soft_delete", [False, True], ids=["deactivate", "soft_delete"]
)
@pytest.mark.parametrize("provider_fails", [False, True])
def test_reindex_cannot_overwrite_document_retirement(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
    soft_delete: bool,
    provider_fails: bool,
) -> None:
    cfg = _chunk_config()
    settings = _settings_for(cfg, migrated_database.database_url)
    ingestion = DefaultIngestionService.create(db_session, chunk_config=cfg)

    def ingest(body: str) -> ReadyRevisionResult:
        return ingestion.ingest(
            SourceDocument(
                source_type="local_file",
                external_id="retirement-race.md",
                title="Retirement race",
                source_url="file://retirement-race.md",
                content=body,
                metadata={},
                source_updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            ),
            "default",
        )

    active = ingest("# Initial version\n\nInitial synthetic content.\n")
    db_session.commit()
    original = DefaultIndexingService.create(db_session, settings=settings)
    published = original.build_index("default")
    db_session.commit()
    ready = ingest("# Next version\n\nUpdated synthetic content.\n")
    assert ready.document_id == active.document_id
    db_session.commit()

    class RetiringProvider(FakeEmbeddingProvider):
        def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
            with session_factory() as admin_session:
                admin = AdminCatalogService(admin_session, settings=settings)
                if soft_delete:
                    admin.soft_delete_document(ready.document_id)
                else:
                    admin.deactivate_document(ready.document_id)
                admin_session.commit()
            if provider_fails:
                raise EmbeddingProviderError("synthetic embedding failure")
            return super().embed_documents(texts)

    rebuild = DefaultIndexingService.create(
        db_session, settings=settings, provider=RetiringProvider()
    )
    error = EmbeddingProviderError if provider_fails else StaleIndexSnapshotError
    with pytest.raises(error):
        rebuild.build_index("default")

    detail = AdminCatalogService(db_session, settings=settings).get_document(
        ready.document_id
    )
    assert detail.active_index_version_id == published.index_version_id
    assert detail.document.active_revision_id is None
    assert {revision.id for revision in detail.revisions} == {
        active.revision_id,
        ready.revision_id,
    }
    assert {revision.status for revision in detail.revisions} == {
        "purged" if soft_delete else "inactive"
    }
    assert all(revision.chunk_count > 0 for revision in detail.revisions)
