"""Exercise document publication through the admin API and durable worker."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import cast

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import create_app
from rag_anchor.config import Settings
from rag_anchor.db.models import KnowledgeBase
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.documents.models import ReadyRevisionResult, SourceDocument
from rag_anchor.embeddings.fake import FakeEmbeddingProvider
from rag_anchor.embeddings.indexing import DefaultIndexingService
from rag_anchor.jobs.worker import JobWorker
from rag_anchor.rag.vector_store import PgVectorStore, VectorSearchRequest

pytestmark = pytest.mark.integration


def test_start_parsing_embeds_only_target_and_retains_published_siblings(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        database_url=migrated_database.database_url,
        embedding_provider="fake",
        embedding_dimensions=8,
        answer_provider="fake",
        jobs_sync=False,
    )
    ingest = DefaultIngestionService.create(db_session)

    def stage(name: str, content: str) -> ReadyRevisionResult:
        result = ingest.ingest(
            SourceDocument(
                source_type="local_file",
                external_id=f"{name}.md",
                title=name,
                source_url=f"file://{name}.md",
                content=content,
                source_updated_at=None,
                metadata={},
            ),
            "default",
        )
        db_session.commit()
        return result

    published = stage("published", "Retain the already published original information.")
    original = DefaultIndexingService.create(db_session, settings=settings).build_index(
        "default"
    )
    db_session.commit()
    sibling_update = stage("published", "Hold this unrelated newer revision for later.")
    target = stage("target", "Index only the selected document about glazed ceramics.")
    waiting = stage(
        "waiting", "Hold this unrelated new document for later publication."
    )

    client = TestClient(create_app(settings=settings, session_factory=session_factory))
    bootstrap = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "publication-admin", "password": "local-admin-pass-1"},
    )
    assert bootstrap.status_code == 200, bootstrap.text
    token = cast(str, bootstrap.json()["data"]["token"])
    headers = {"Authorization": f"Bearer {token}"}
    url = f"/api/v1/admin/documents/{target.document_id}/publish-index"
    assert client.post(url).status_code == 401
    assert (
        client.post(
            "/api/v1/admin/documents/missing/publish-index", headers=headers
        ).status_code
        == 404
    )
    assert (
        client.post(
            url, headers=headers, json={"revision_id": published.revision_id}
        ).status_code
        == 409
    )
    response = client.post(
        url, headers=headers, json={"revision_id": target.revision_id}
    )
    assert response.status_code == 202, response.text
    assert response.json()["data"]["kind"] == "publish_document_index"
    assert response.json()["data"]["target_revision_id"] == target.revision_id
    job_id = cast(str, response.json()["data"]["id"])
    assert client.post(url, headers=headers).json()["data"]["id"] == job_id

    embedded: list[str] = []
    embed = FakeEmbeddingProvider.embed_documents

    def record_embedding(
        provider: FakeEmbeddingProvider, texts: Sequence[str]
    ) -> list[list[float]]:
        embedded.extend(texts)
        return embed(provider, texts)

    monkeypatch.setattr(FakeEmbeddingProvider, "embed_documents", record_embedding)
    worker = JobWorker(
        session_factory=session_factory,
        settings=settings,
        worker_id="publication-worker",
        lease_seconds=60,
        poll_interval_seconds=0.01,
    )
    assert worker.run_once() is True
    job = client.get(f"/api/v1/admin/jobs/{job_id}", headers=headers).json()["data"]
    assert job["status"] == "succeeded", job
    assert len(embedded) == target.chunk_count
    assert all("glazed ceramics" in text for text in embedded)
    assert worker.run_once() is False

    kb = db_session.get(KnowledgeBase, "default", populate_existing=True)
    assert kb is not None and kb.active_index_version_id is not None
    assert kb.active_index_version_id != original.index_version_id
    matches = PgVectorStore(db_session).search(
        VectorSearchRequest(
            query_vector=(1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            knowledge_base_id="default",
            index_version_id=kb.active_index_version_id,
            top_k=10,
            candidate_k=10,
        )
    )
    matched_revisions = {match.chunk.revision_id for match in matches}
    assert {published.revision_id, target.revision_id} == matched_revisions
    assert {sibling_update.revision_id, waiting.revision_id}.isdisjoint(
        matched_revisions
    )

    # A model dimension change requires a full rebuild before vectors can mix.
    valid_index_id = kb.active_index_version_id
    embedded.clear()
    mismatched = client.post(
        f"/api/v1/admin/documents/{waiting.document_id}/publish-index", headers=headers
    )
    assert mismatched.status_code == 202, mismatched.text
    upgraded_worker = JobWorker(
        session_factory=session_factory,
        settings=replace(settings, embedding_dimensions=16),
        worker_id="publication-worker-new-model",
        lease_seconds=60,
        poll_interval_seconds=0.01,
    )
    assert upgraded_worker.run_once() is True
    mismatched_id = mismatched.json()["data"]["id"]
    failed = client.get(f"/api/v1/admin/jobs/{mismatched_id}", headers=headers)
    assert failed.json()["data"]["status"] == "failed"
    assert failed.json()["data"]["error_message"] == "DocumentIndexRequiresRebuild"
    assert not embedded
    db_session.refresh(kb)
    assert kb.active_index_version_id == valid_index_id
    waiting_detail = client.get(
        f"/api/v1/admin/documents/{waiting.document_id}", headers=headers
    )
    assert waiting_detail.json()["data"]["revisions"][0]["status"] == "ready"

    rebuild = client.post(
        "/api/v1/admin/knowledge-bases/default/reindex", headers=headers
    )
    assert rebuild.status_code == 202, rebuild.text
    assert upgraded_worker.run_once() is True
    rebuilt_id = rebuild.json()["data"]["id"]
    assert (
        client.get(f"/api/v1/admin/jobs/{rebuilt_id}", headers=headers).json()["data"][
            "status"
        ]
        == "succeeded"
    )
    assert (
        len(embedded)
        == sibling_update.chunk_count + target.chunk_count + waiting.chunk_count
    )
    db_session.refresh(kb)
    assert kb.active_index_version_id != valid_index_id
    waiting_detail = client.get(
        f"/api/v1/admin/documents/{waiting.document_id}", headers=headers
    )
    assert (
        waiting_detail.json()["data"]["document"]["active_revision_id"]
        == waiting.revision_id
    )
