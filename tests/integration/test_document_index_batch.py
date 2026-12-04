"""Batch publication through the admin API and PostgreSQL job queue."""

from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from time import sleep
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import create_app
from rag_anchor.config import Settings
from rag_anchor.db.models import Job, KnowledgeBase
from rag_anchor.db.repositories import SqlAlchemyDocumentRepository
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.documents.models import ReadyRevisionResult, SourceDocument
from rag_anchor.embeddings import indexing as indexing_module
from rag_anchor.embeddings.fake import FakeEmbeddingProvider
from rag_anchor.embeddings.indexing import DefaultIndexingService
from rag_anchor.embeddings.provider import EmbeddingProviderError
from rag_anchor.jobs.worker import JobWorker

pytestmark = pytest.mark.integration

BASE = "/api/v1/admin/knowledge-bases/default"
POST = BASE + "/documents/publish-index"
GET = BASE + "/document-index-jobs"


def _stage(db: Session, name: str, *, kb: str = "default") -> ReadyRevisionResult:
    result = DefaultIngestionService.create(db).ingest(
        SourceDocument(
            source_type="local_file",
            external_id=f"{name}.md",
            title=name,
            source_url=f"file://{name}.md",
            content=f"# {name}\n\nSynthetic evidence about {name}.",
            source_updated_at=None,
            metadata={},
        ),
        kb,
    )
    db.commit()
    return result


def _target(item: ReadyRevisionResult) -> dict[str, str]:
    return {"document_id": item.document_id, "revision_id": item.revision_id}


def _client(
    settings: Settings, session_factory: sessionmaker[Session]
) -> tuple[TestClient, dict[str, str]]:
    client = TestClient(create_app(settings=settings, session_factory=session_factory))
    response = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "batch-admin", "password": "test-batch-admin-1"},
    )
    assert response.status_code == 200, response.text
    token = cast(str, response.json()["data"]["token"])
    return client, {"Authorization": f"Bearer {token}"}


def test_batch_submission_is_scoped_and_reports_each_target(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    db_session.add(KnowledgeBase(id="outside", name="Outside library"))
    db_session.commit()
    first = _stage(db_session, "Ceramics")
    retired = _stage(db_session, "Retired handbook")
    stale = _stage(db_session, "Metalworking")
    outside = _stage(db_session, "Unrelated library", kb="outside")
    client, headers = _client(migrated_database, session_factory)
    schema = client.get("/openapi.json").json()["paths"]
    for path, method, statuses in (
        ("documents/publish-index", "post", {"202", "401", "404", "409", "422"}),
        ("document-index-jobs", "get", {"200", "401", "404", "422"}),
    ):
        entry = schema["/api/v1/admin/knowledge-bases/{knowledge_base_id}/" + path][
            method
        ]
        assert set(entry["responses"]) == statuses
        assert entry["security"] == [{"Bearer": []}]
    retirement = client.post(
        f"/api/v1/admin/documents/{retired.document_id}/deactivate", headers=headers
    )
    assert retirement.status_code == 200, retirement.text

    assert client.post(POST, json={"targets": [_target(first)]}).status_code == 401
    assert client.get(GET, params={"job_id": "unknown"}).status_code == 401
    for invalid_job in ("", "invalid\x00id"):
        assert (
            client.get(GET, headers=headers, params={"job_id": invalid_job}).status_code
            == 422
        )
    for invalid in (
        [],
        [_target(first)] * 2,
        [{"document_id": "invalid\x00id", "revision_id": "rev"}],
        [{"document_id": first.document_id, "revision_id": "invalid\x00id"}],
        [{"document_id": f"doc-{i}", "revision_id": "rev"} for i in range(21)],
    ):
        assert (
            client.post(POST, headers=headers, json={"targets": invalid}).status_code
            == 422
        )

    targets = [
        _target(first),
        _target(retired),
        {**_target(stale), "revision_id": "old-version"},
        _target(outside),
        {"document_id": "missing", "revision_id": "missing"},
    ]
    response = client.post(POST, headers=headers, json={"targets": targets})
    assert response.status_code == 202, response.text
    items = response.json()["data"]["items"]
    assert [item["document_id"] for item in items] == [
        item["document_id"] for item in targets
    ]
    assert [item["error"] for item in items] == [
        None,
        "document_retired",
        "revision_changed",
        "document_not_found",
        "document_not_found",
    ]
    first_job = cast(str, items[0]["job_id"])
    assert first_job
    repeated = client.post(POST, headers=headers, json={"targets": [_target(first)]})
    assert repeated.json()["data"]["items"][0]["job_id"] == first_job

    outside_submit = client.post(
        "/api/v1/admin/knowledge-bases/outside/documents/publish-index",
        headers=headers,
        json={"targets": [_target(outside)]},
    )
    outside_job = cast(str, outside_submit.json()["data"]["items"][0]["job_id"])
    listing = client.get(
        GET, headers=headers, params={"job_id": [outside_job, first_job, "missing"]}
    )
    assert listing.status_code == 200, listing.text
    (entry,) = listing.json()["data"]["items"]
    assert entry["title"] == "Ceramics"
    assert entry["job"]["id"] == first_job
    assert entry["job"]["target_revision_id"] == first.revision_id
    listing = client.get(
        "/api/v1/admin/jobs", headers=headers, params={"knowledge_base_id": "default"}
    )
    ordinary = next(
        item for item in listing.json()["data"]["items"] if item["id"] == first_job
    )
    assert ordinary["document_title"] == "Ceramics"
    detail = client.get(f"/api/v1/admin/jobs/{first_job}", headers=headers).json()[
        "data"
    ]
    assert detail["document_title"] == "Ceramics"
    assert detail["target_revision_id"] == first.revision_id

    assert entry["job"]["status"] == "pending"


def test_batch_enqueue_rolls_back_when_a_later_job_cannot_be_written(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    first = _stage(db_session, "First synthetic draft")
    second = _stage(db_session, "Second synthetic draft")
    client, headers = _client(migrated_database, session_factory)

    def fail_second_job(session: Session, _context: object, _instances: object) -> None:
        if any(
            isinstance(row, Job) and row.document_id == second.document_id
            for row in session.new
        ):
            raise OperationalError(
                "synthetic insert", {}, RuntimeError("synthetic insertion failure")
            )

    event.listen(session_factory, "before_flush", fail_second_job)
    try:
        failed = client.post(
            POST,
            headers=headers,
            json={"targets": [_target(first), _target(second)]},
        )
        assert failed.status_code == 503, failed.text
        assert failed.json()["code"] == 50301
    finally:
        event.remove(session_factory, "before_flush", fail_second_job)

    listed = client.get(
        "/api/v1/admin/jobs", headers=headers, params={"knowledge_base_id": "default"}
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["data"]["items"] == []


def test_batch_jobs_keep_successes_when_a_sibling_fails_or_is_cancelled(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = replace(
        migrated_database,
        embedding_provider="fake",
        embedding_dimensions=8,
        answer_provider="fake",
        jobs_sync=False,
    )
    original = _stage(db_session, "Established baseline")
    DefaultIndexingService.create(db_session, settings=settings).build_index("default")
    db_session.commit()
    success = _stage(db_session, "Ceramicglaze validation")
    failure = _stage(db_session, "Phosphorbatch failure")
    cancelled = _stage(db_session, "Cancelled source")
    waiting = _stage(db_session, "Unselected fixture")

    client, headers = _client(settings, session_factory)
    targets = [_target(success), _target(failure), _target(cancelled)]
    enqueued = client.post(POST, headers=headers, json={"targets": targets})
    assert enqueued.status_code == 202, enqueued.text
    ids = [item["job_id"] for item in enqueued.json()["data"]["items"]]
    assert (
        client.post(f"/api/v1/admin/jobs/{ids[2]}/cancel", headers=headers).status_code
        == 200
    )

    embedded: list[str] = []
    failed_once = False
    embed = FakeEmbeddingProvider.embed_documents

    def fail_one_document(
        provider: FakeEmbeddingProvider, texts: Sequence[str]
    ) -> list[list[float]]:
        nonlocal failed_once
        embedded.extend(texts)
        if not failed_once and any("Phosphorbatch" in text for text in texts):
            failed_once = True
            raise EmbeddingProviderError("synthetic provider failure")
        return embed(provider, texts)

    monkeypatch.setattr(FakeEmbeddingProvider, "embed_documents", fail_one_document)
    worker = JobWorker(
        session_factory=session_factory,
        settings=settings,
        worker_id="batch-worker",
        lease_seconds=60,
        poll_interval_seconds=0.01,
    )
    assert worker.run_once()
    assert worker.run_once()
    assert not worker.run_once()
    tracked = client.get(GET, headers=headers, params={"job_id": ids})
    jobs = {
        entry["job"]["id"]: entry["job"] for entry in tracked.json()["data"]["items"]
    }
    assert [jobs[job_id]["status"] for job_id in ids] == [
        "succeeded",
        "failed",
        "cancelled",
    ]

    def document(doc: ReadyRevisionResult) -> dict[str, object]:
        response = client.get(
            f"/api/v1/admin/documents/{doc.document_id}", headers=headers
        )
        assert response.status_code == 200, response.text
        return cast(dict[str, object], response.json()["data"]["document"])

    assert document(success)["active_revision_id"] == success.revision_id
    assert document(original)["active_revision_id"] == original.revision_id
    assert document(failure)["active_revision_id"] is None
    assert document(cancelled)["active_revision_id"] is None
    assert document(waiting)["active_revision_id"] is None

    retried = client.post(POST, headers=headers, json={"targets": [_target(failure)]})
    retry_id = retried.json()["data"]["items"][0]["job_id"]
    assert retry_id and retry_id != ids[1]
    assert worker.run_once()
    assert not worker.run_once()
    assert document(failure)["active_revision_id"] == failure.revision_id
    assert sum("Ceramicglaze" in text for text in embedded) == 1
    assert sum("Phosphorbatch" in text for text in embedded) == 2
    assert not any(
        word in text
        for text in embedded
        for word in ("Established baseline", "Cancelled source", "Unselected fixture")
    )

    response = client.post(
        "/api/v1/query",
        json={
            "question": "What is Ceramicglaze validation?",
            "knowledge_base_id": "default",
        },
    )
    assert response.status_code == 200, response.text
    citations = response.json()["data"]["citations"]
    citation = next(
        item for item in citations if item["document_id"] == success.document_id
    )
    location = client.get(
        f"{BASE}/documents/{success.document_id}/chunks/{citation['chunk_id']}",
        headers=headers,
    )
    assert location.status_code == 200, location.text
    assert location.json()["data"]["revision_id"] == success.revision_id
    assert all(
        citation["document_id"] not in {cancelled.document_id, waiting.document_id}
        for citation in citations
    )


@pytest.mark.parametrize("cancel_first", [True, False])
def test_running_batch_cancellation_and_publication_have_one_winner(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
    cancel_first: bool,
) -> None:
    settings = replace(migrated_database, embedding_provider="fake", jobs_sync=False)
    target = _stage(db_session, "Cancellable publication")
    client, headers = _client(settings, session_factory)
    submitted = client.post(POST, headers=headers, json={"targets": [_target(target)]})
    assert submitted.status_code == 202, submitted.text
    job_id = submitted.json()["data"]["items"][0]["job_id"]
    gate = Event()
    resume = Event()
    cancel_sent = Event()

    def before_publication() -> None:
        gate.set()
        assert resume.wait(10)

    if cancel_first:
        lock_library = indexing_module.lock_knowledge_base

        def pause_before_library_lock(session: Session, knowledge_base_id: str):
            before_publication()
            return lock_library(session, knowledge_base_id)

        monkeypatch.setattr(
            indexing_module, "lock_knowledge_base", pause_before_library_lock
        )
    else:
        publish = SqlAlchemyDocumentRepository.publish_index

        def pause_at_publication(
            repository: SqlAlchemyDocumentRepository, *args: Any, **kwargs: Any
        ) -> None:
            before_publication()
            publish(repository, *args, **kwargs)

        monkeypatch.setattr(
            SqlAlchemyDocumentRepository, "publish_index", pause_at_publication
        )

    worker = JobWorker(
        session_factory=session_factory,
        settings=settings,
        worker_id="cancellable-batch-worker",
        lease_seconds=60,
        poll_interval_seconds=0.01,
    )

    def cancel() -> int:
        cancel_sent.set()
        return client.post(
            f"/api/v1/admin/jobs/{job_id}/cancel", headers=headers
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as tasks:
        running = tasks.submit(worker.run_once)
        assert gate.wait(10)
        try:
            pending_cancel = tasks.submit(cancel)
            assert cancel_sent.wait(10)
            if cancel_first:
                assert pending_cancel.result(timeout=10) == 200
            else:
                with pytest.raises(TimeoutError):
                    pending_cancel.result(timeout=0.2)
        finally:
            resume.set()
        assert running.result(timeout=10)
        assert pending_cancel.result(timeout=10) == (200 if cancel_first else 409)

    tracked = client.get(GET, headers=headers, params={"job_id": [job_id]})
    job = tracked.json()["data"]["items"][0]["job"]
    assert job["status"] == ("cancelled" if cancel_first else "succeeded")
    library = client.get(BASE, headers=headers).json()["data"]
    assert bool(library["active_index_version_id"]) is not cancel_first


def test_concurrent_inline_batches_both_complete_without_a_worker(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = replace(
        migrated_database,
        embedding_provider="fake",
        embedding_dimensions=8,
        jobs_sync=True,
    )
    first = _stage(db_session, "Inline first batch document")
    second = _stage(db_session, "Inline second batch document")
    client, headers = _client(settings, session_factory)
    started = Event()
    release = Event()
    embed = FakeEmbeddingProvider.embed_documents

    def hold_first_embedding(
        provider: FakeEmbeddingProvider, texts: Sequence[str]
    ) -> list[list[float]]:
        if any("Inline first batch" in text for text in texts):
            started.set()
            assert release.wait(10)
        return embed(provider, texts)

    monkeypatch.setattr(FakeEmbeddingProvider, "embed_documents", hold_first_embedding)

    def submit(target: ReadyRevisionResult) -> str:
        result = client.post(POST, headers=headers, json={"targets": [_target(target)]})
        assert result.status_code == 202, result.text
        return cast(str, result.json()["data"]["items"][0]["job_id"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(submit, first)
        assert started.wait(10)
        two = pool.submit(submit, second)
        try:
            with pytest.raises(TimeoutError):
                two.result(timeout=0.2)
        finally:
            release.set()
        ids = [one.result(timeout=10), two.result(timeout=10)]

    listing = client.get(GET, headers=headers, params={"job_id": ids})
    assert listing.status_code == 200, listing.text
    assert {row["job"]["status"] for row in listing.json()["data"]["items"]} == {
        "succeeded"
    }


def test_index_publication_keeps_a_valid_fence_through_lease_expiry(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = replace(
        migrated_database,
        embedding_provider="fake",
        jobs_sync=False,
        job_lease_seconds=3,
    )
    target = _stage(db_session, "Slow synthetic publication")
    client, headers = _client(settings, session_factory)
    queued = client.post(POST, headers=headers, json={"targets": [_target(target)]})
    assert queued.status_code == 202, queued.text
    job_id = queued.json()["data"]["items"][0]["job_id"]
    publish = SqlAlchemyDocumentRepository.publish_index

    def delayed_publish(
        repository: SqlAlchemyDocumentRepository, *args: Any, **kwargs: Any
    ) -> None:
        sleep(3.4)
        publish(repository, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyDocumentRepository, "publish_index", delayed_publish)
    worker = JobWorker(
        session_factory=session_factory,
        settings=settings,
        worker_id="slow-publication-worker",
        lease_seconds=3,
        poll_interval_seconds=0.01,
    )
    assert worker.run_once()
    tracked = client.get(GET, headers=headers, params={"job_id": job_id})
    assert tracked.status_code == 200, tracked.text
    assert tracked.json()["data"]["items"][0]["job"]["status"] == "succeeded"
    library = client.get("/api/v1/admin/knowledge-bases/default", headers=headers)
    assert library.json()["data"]["active_index_version_id"] is not None
