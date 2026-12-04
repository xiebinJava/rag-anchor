"""Publication boundaries exercised with real PostgreSQL and durable jobs."""

from __future__ import annotations

import json
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from threading import Barrier, Event

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import create_app
from rag_anchor.config import Settings
from rag_anchor.db.models import Document, DocumentRevision, IndexVersion, KnowledgeBase
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.documents.models import ReadyRevisionResult, SourceDocument
from rag_anchor.embeddings.fake import FakeEmbeddingProvider
from rag_anchor.embeddings.indexing import (
    DefaultIndexingService,
    DocumentIndexRequiresRebuild,
)
from rag_anchor.embeddings.provider import EmbeddingProviderError
from rag_anchor.embeddings.remote import build_http_json_embedding_provider
from rag_anchor.jobs import runner
from rag_anchor.jobs.service import JobService
from rag_anchor.jobs.worker import JobWorker
from rag_anchor.providers.http_json import HttpJsonTransport

pytestmark = pytest.mark.integration


@pytest.fixture
def indexing_settings(migrated_database: Settings) -> Settings:
    return Settings(
        database_url=migrated_database.database_url,
        embedding_provider="fake",
        embedding_dimensions=8,
        answer_provider="fake",
        jobs_sync=False,
    )


def _stage(db: Session, source: str, text: str) -> ReadyRevisionResult:
    result = DefaultIngestionService.create(db).ingest(
        SourceDocument(
            source_type="local_file",
            external_id=f"{source}.md",
            source_url=f"file://{source}.md",
            title=source,
            content=text,
            source_updated_at=None,
            metadata={},
        ),
        "default",
    )
    db.commit()
    return result


def _enqueue(db: Session, doc: ReadyRevisionResult) -> str:
    job = JobService(db).enqueue_publish_document_index(doc.document_id)
    db.commit()
    return job.id


def _worker(factory: sessionmaker[Session], settings: Settings, name: str) -> JobWorker:
    return JobWorker(
        session_factory=factory,
        settings=settings,
        worker_id=name,
        lease_seconds=60,
        poll_interval_seconds=0.01,
    )


def _active_revision(db: Session, doc: ReadyRevisionResult) -> str | None:
    current = db.get(Document, doc.document_id, populate_existing=True)
    assert current is not None
    return current.active_revision_id


def test_publishing_newest_ready_version_retires_superseded_candidates(
    db_session: Session,
    session_factory: sessionmaker[Session],
    indexing_settings: Settings,
) -> None:
    earlier = _stage(db_session, "same-source", "An earlier draft about pine wood.")
    latest = _stage(db_session, "same-source", "An updated draft about ceramics.")
    worker = _worker(session_factory, indexing_settings, "repeat-publication")
    for _ in range(2):
        job_id = _enqueue(db_session, latest)
        assert worker.run_once()
        assert JobService(db_session).get(job_id).status == "succeeded"
        assert _active_revision(db_session, latest) == latest.revision_id
    earlier_revision = db_session.get(
        DocumentRevision, earlier.revision_id, populate_existing=True
    )
    assert earlier_revision and earlier_revision.status == "inactive"

    # A legacy index can already have a stale ready revision beside a newer active one.
    current = db_session.get(DocumentRevision, latest.revision_id)
    assert current is not None
    current.staged_at = None
    earlier_revision.staged_at = None
    earlier_revision.status = "ready"
    db_session.commit()
    stale = _enqueue(db_session, latest)
    assert worker.run_once()
    assert JobService(db_session).get(stale).status == "succeeded"
    assert _active_revision(db_session, latest) == latest.revision_id

    restaged = _stage(db_session, "same-source", "An earlier draft about pine wood.")
    assert restaged.revision_id == earlier.revision_id
    explicit = _enqueue(db_session, restaged)
    assert worker.run_once()
    assert JobService(db_session).get(explicit).status == "succeeded"
    assert _active_revision(db_session, restaged) == earlier.revision_id


def test_new_revision_does_not_reuse_running_job_for_older_revision(
    db_session: Session,
    session_factory: sessionmaker[Session],
    indexing_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    older = _stage(db_session, "same-source", "The earlier source content.")
    first = _enqueue(db_session, older)
    started = Event()
    resume = Event()
    embed = FakeEmbeddingProvider.embed_documents

    def hold(
        provider: FakeEmbeddingProvider, texts: Sequence[str]
    ) -> list[list[float]]:
        started.set()
        assert resume.wait(10)
        return embed(provider, texts)

    monkeypatch.setattr(FakeEmbeddingProvider, "embed_documents", hold)
    worker = _worker(session_factory, indexing_settings, "version-bound")
    with ThreadPoolExecutor(max_workers=1) as tasks:
        running = tasks.submit(worker.run_once)
        try:
            assert started.wait(10)
            newest = _stage(db_session, "same-source", "The newest source content.")
            second = _enqueue(db_session, newest)
            assert second != first
            assert _enqueue(db_session, newest) == second
        finally:
            resume.set()
        assert running.result(timeout=15)

    assert JobService(db_session).get(first).status == "failed"
    assert worker.run_once()
    assert JobService(db_session).get(second).status == "succeeded"
    assert _active_revision(db_session, newest) == newest.revision_id


def test_document_and_full_rebuild_retry_a_concurrent_index_change(
    db_session: Session,
    session_factory: sessionmaker[Session],
    indexing_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stage(db_session, "retained", "Already published reference material.")
    DefaultIndexingService.create(db_session, settings=indexing_settings).build_index(
        "default"
    )
    db_session.commit()
    a = _stage(db_session, "first", "Content for the first document.")
    b = _stage(db_session, "second", "Content for the second document.")
    single = _enqueue(db_session, a)
    rebuild = JobService(db_session).enqueue_reindex_knowledge_base("default")
    db_session.commit()
    jobs = [single, rebuild.id]
    rendezvous = Barrier(2, timeout=10)
    embed = FakeEmbeddingProvider.embed_documents

    def synchronize(
        provider: FakeEmbeddingProvider, texts: Sequence[str]
    ) -> list[list[float]]:
        rendezvous.wait()
        return embed(provider, texts)

    workers = [
        _worker(session_factory, indexing_settings, f"parallel-{idx}")
        for idx in range(2)
    ]

    def no_delay(_attempt: int, *, now: datetime | None = None) -> datetime:
        return now or datetime.now(UTC)

    with monkeypatch.context() as immediate:
        immediate.setattr(runner, "compute_run_after", no_delay)
        immediate.setattr(FakeEmbeddingProvider, "embed_documents", synchronize)
        with ThreadPoolExecutor(max_workers=2) as tasks:
            runs = [tasks.submit(worker.run_once) for worker in workers]
            assert all(future.result(timeout=20) for future in runs)

    attempts = [JobService(db_session).get(job) for job in jobs]
    assert {item.status for item in attempts} == {"pending", "succeeded"}
    assert workers[0].run_once()
    assert all(JobService(db_session).get(job).status == "succeeded" for job in jobs)
    assert _active_revision(db_session, a) == a.revision_id
    assert _active_revision(db_session, b) == b.revision_id


def test_full_rebuild_retries_already_staged_content_after_provider_failure(
    db_session: Session,
    session_factory: sessionmaker[Session],
    indexing_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stage(db_session, "retained", "Earlier published reference material.")
    previous = DefaultIndexingService.create(
        db_session, settings=indexing_settings
    ).build_index("default")
    db_session.commit()
    target = _stage(db_session, "upload", "A recently uploaded reference document.")

    def unavailable(
        _: FakeEmbeddingProvider, _texts: Sequence[str]
    ) -> list[list[float]]:
        raise EmbeddingProviderError("Temporary provider outage")

    failed = JobService(db_session).enqueue_reindex_knowledge_base("default")
    db_session.commit()
    worker = _worker(session_factory, indexing_settings, "provider-recovery")
    with monkeypatch.context() as outage:
        outage.setattr(FakeEmbeddingProvider, "embed_documents", unavailable)
        assert worker.run_once()

    assert JobService(db_session).get(failed.id).status == "failed"
    kb = db_session.get(KnowledgeBase, "default", populate_existing=True)
    assert kb and kb.active_index_version_id == previous.index_version_id
    retry = JobService(db_session).enqueue_reindex_knowledge_base("default")
    db_session.commit()
    assert worker.run_once()
    assert JobService(db_session).get(retry.id).status == "succeeded"
    assert _active_revision(db_session, target) == target.revision_id


def test_endpoint_change_blocks_vector_reuse_without_provider_snapshot(
    db_session: Session, indexing_settings: Settings
) -> None:
    requests: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        payload = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": payload["model"],
                "data": [
                    {"index": index, "embedding": [1, 0, 0, 0]}
                    for index, _ in enumerate(payload["input"])
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:

        def build(endpoint: str) -> DefaultIndexingService:
            runtime = replace(
                indexing_settings,
                embedding_provider="openai",
                embedding_model_key="synthetic-model",
                embedding_version="stable-alias",
                embedding_dimensions=4,
                embedding_endpoint=endpoint,
                embedding_token="synthetic-token",
            )
            transport = HttpJsonTransport(
                endpoint=endpoint,
                token="synthetic-token",
                connect_timeout_seconds=1,
                read_timeout_seconds=1,
                total_timeout_seconds=5,
                max_retries=0,
                role="embedding",
                client=client,
            )
            return DefaultIndexingService.create(
                db_session,
                settings=runtime,
                provider=build_http_json_embedding_provider(
                    runtime, transport=transport
                ),
            )

        _stage(db_session, "old", "Reference material encoded by the first service.")
        previous = build("https://first.example.test/embeddings").build_index("default")
        db_session.commit()
        target = _stage(db_session, "new", "New material ready for publication.")
        requests.clear()
        with pytest.raises(DocumentIndexRequiresRebuild):
            build("https://other.example.test/embeddings").build_index(
                "default", document_id=target.document_id
            )
        db_session.rollback()
        kb = db_session.get(KnowledgeBase, "default", populate_existing=True)
        assert not requests
        assert kb and kb.active_index_version_id == previous.index_version_id

        same_service = build("https://first.example.test/embeddings")
        new_index = same_service.build_index("default", document_id=target.document_id)
        db_session.commit()
        assert len(requests) == 1
        assert new_index.document_count == 2
        assert _active_revision(db_session, target) == target.revision_id

        # Existing snapshots without a recorded provider require a full rebuild.
        legacy = db_session.get(IndexVersion, new_index.index_version_id)
        assert legacy is not None
        legacy.embedding_provider_fingerprint = None
        db_session.commit()
        third = _stage(db_session, "third", "Another document waiting for publication.")
        requests.clear()
        with pytest.raises(DocumentIndexRequiresRebuild):
            same_service.build_index("default", document_id=third.document_id)
        db_session.rollback()
        assert not requests


def test_ready_filter_includes_new_and_updated_documents(
    db_session: Session,
    session_factory: sessionmaker[Session],
    indexing_settings: Settings,
) -> None:
    original = _stage(db_session, "updated", "Previously published text.")
    DefaultIndexingService.create(db_session, settings=indexing_settings).build_index(
        "default"
    )
    db_session.commit()
    updated = _stage(db_session, "updated", "New text in the published document.")
    waiting = _stage(db_session, "new", "A new document waiting for its first index.")
    client = TestClient(
        create_app(settings=indexing_settings, session_factory=session_factory)
    )
    bootstrap = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "ready-filter", "password": "isolated-review-password"},
    )
    assert bootstrap.status_code == 200
    token = bootstrap.json()["data"]["token"]
    response = client.get(
        "/api/v1/admin/knowledge-bases/default/documents",
        params={"status": "ready"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200
    items = {item["id"]: item for item in response.json()["data"]["items"]}
    assert set(items) == {updated.document_id, waiting.document_id}
    assert items[updated.document_id]["active_revision_id"] == original.revision_id
    assert items[updated.document_id]["ready_revision_id"] == updated.revision_id
    assert items[waiting.document_id]["ready_revision_id"] == waiting.revision_id
