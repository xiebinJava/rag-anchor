"""Check single-document reparse through the management and query APIs."""

from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from httpx import Client, Response
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import create_app
from rag_anchor.config import Settings
from rag_anchor.db.models import DocumentSourceContent
from rag_anchor.embeddings.indexing import (
    DefaultIndexingService,
    StaleIndexSnapshotError,
)
from rag_anchor.embeddings.provider import EmbeddingProviderError
from rag_anchor.jobs.worker import JobWorker

pytestmark = pytest.mark.integration

QUESTION = "What is the orbitalreparse marker?"
PARAGRAPH = (
    "The orbitalreparse marker identifies this sample storage catalog. "
    "Technicians record storage labels and inventory locations. "
    "Readers verify the register when the quarterly catalog is published."
)
MARKDOWN = "# Storage catalog\n\n" + "\n\n".join([PARAGRAPH] * 5) + "\n"
SMALLER_CONFIG = {
    "target_tokens": 32,
    "overlap_tokens": 4,
    "min_tokens": 8,
    "max_tokens": 40,
    "strategy": "structure",
}


def _data(response: Response, status: int = 200) -> Any:
    assert response.status_code == status, response.json()
    return response.json()["data"]


def _console_settings(migrated_database: Settings) -> Settings:
    return Settings(
        database_url=migrated_database.database_url,
        embedding_provider="fake",
        answer_provider="fake",
        embedding_dimensions=8,
        chunk_size=64,
        chunk_overlap=8,
        chunk_min_size=12,
        chunk_max_size=90,
        jobs_sync=True,
        ready_check_ttl_seconds=0,
    )


@pytest.fixture
def console(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
) -> tuple[Client, str]:
    client = cast(
        Client,
        TestClient(
            create_app(
                settings=_console_settings(migrated_database),
                session_factory=session_factory,
            )
        ),
    )
    session = _data(
        client.post(
            "/api/v1/auth/bootstrap",
            json={"username": "test_reparse_admin", "password": "local-test-pass-1"},
        )
    )
    client.headers["Authorization"] = f"Bearer {session['token']}"
    library = _data(
        client.post("/api/v1/admin/knowledge-bases", json={"name": "Reparse catalog"})
    )
    return client, f"/api/v1/admin/knowledge-bases/{library['id']}"


def _upload(client: Client, library: str) -> Any:
    preview = _data(
        client.post(
            "/api/v1/admin/document-previews",
            data={"knowledge_base_id": library.rsplit("/", 1)[-1]},
            files={"file": ("sample-catalog.md", MARKDOWN.encode(), "text/markdown")},
        )
    )
    return _data(
        client.post(
            f"/api/v1/admin/document-previews/{preview['preview_id']}/commit",
            json={
                "content_hash": preview["content_hash"],
                "chunk_config_hash": preview["chunk_config_hash"],
            },
        )
    )


def _rebuild(client: Client, library: str, reparse_id: str | None = None) -> Any:
    body = {"reparse_id": reparse_id} if reparse_id else None
    job = _data(client.post(library + "/reindex", json=body), status=202)
    return _data(client.get(f"/api/v1/admin/jobs/{job['id']}"))


def _request_for_reparse(client: Client, library: str, active: Any) -> dict[str, str]:
    defaults = _data(client.put(library + "/chunk-config", json=SMALLER_CONFIG))
    return {
        "expected_active_revision_id": active["revision_id"],
        "expected_chunk_config_hash": defaults["chunk_config_hash"],
    }


def _cited_revision(client: Client, library: str) -> str:
    result = _data(
        client.post(
            "/api/v1/query",
            json={
                "question": QUESTION,
                "knowledge_base_id": library.rsplit("/", 1)[-1],
            },
        )
    )
    assert result["answer"]
    citation = result["citations"][0]
    location = _data(
        client.get(
            library
            + f"/documents/{citation['document_id']}/chunks/{citation['chunk_id']}"
        )
    )
    return str(location["revision_id"])


def test_reparse_stages_one_revision_without_changing_published_citations(
    console: tuple[Client, str],
    queued_rebuilds: tuple[Client, JobWorker],
) -> None:
    client, library = console
    original = _upload(client, library)
    assert _rebuild(client, library)["status"] == "succeeded"
    path = f"/api/v1/admin/documents/{original['document_id']}"
    previous_index = _data(client.get(library))["active_index_version_id"]
    queued, worker = queued_rebuilds
    generic_job = _data(queued.post(library + "/reindex"), status=202)
    requested = _request_for_reparse(client, library, original)

    with ThreadPoolExecutor(max_workers=2) as requests:
        first = requests.submit(client.post, path + "/reparse", json=requested)
        second = requests.submit(client.post, path + "/reparse", json=requested)
        staged = _data(first.result())
        assert _data(second.result()) == staged
    assert staged["status"] == "ready"
    assert staged["document_id"] == original["document_id"]
    assert staged["revision_id"] != original["revision_id"]
    assert staged["chunk_count"] > original["chunk_count"]

    detail = _data(client.get(path))
    assert detail["reparse_status"] == "available"
    assert detail["document"]["active_revision_id"] == original["revision_id"]
    assert detail["active_index_version_id"] == previous_index
    assert len(detail["revisions"]) == 2
    revised = next(
        item for item in detail["revisions"] if item["id"] == staged["revision_id"]
    )
    assert revised["content_hash"] == original["content_hash"]
    assert revised["chunk_config_json"]["target_tokens"] == 32
    assert _cited_revision(client, library) == original["revision_id"]

    assert worker.run_once()
    assert (
        _data(client.get(f"/api/v1/admin/jobs/{generic_job['id']}"))["status"]
        == "succeeded"
    )
    assert _cited_revision(client, library) == original["revision_id"]

    assert revised["reparse_id"] == staged["reparse_id"]
    publication = _rebuild(client, library, staged["reparse_id"])
    assert publication["status"] == "succeeded"
    assert publication["reparse_id"] == staged["reparse_id"]
    assert _cited_revision(client, library) == staged["revision_id"]
    detail = _data(client.get(path))
    assert detail["document"]["active_revision_id"] == staged["revision_id"]
    assert detail["active_index_version_id"] != previous_index
    previous = next(
        item for item in detail["revisions"] if item["id"] == original["revision_id"]
    )
    assert previous["status"] == "inactive"
    assert previous["chunk_config_json"]["target_tokens"] == 64


def test_reparse_requires_fresh_confirmation_to_replace_a_candidate(
    console: tuple[Client, str],
) -> None:
    client, library = console
    original = _upload(client, library)
    assert _rebuild(client, library)["status"] == "succeeded"
    path = f"/api/v1/admin/documents/{original['document_id']}"
    request = _request_for_reparse(client, library, original)
    unauthorized = client.post(
        path + "/reparse", json=request, headers={"Authorization": ""}
    )
    assert unauthorized.status_code == 401
    assert client.post(path + "/reparse", json={}).status_code == 422
    wrong_revision = {**request, "expected_active_revision_id": "old-revision"}
    assert client.post(path + "/reparse", json=wrong_revision).status_code == 409
    assert len(_data(client.get(path))["revisions"]) == 1

    staged = _data(client.post(path + "/reparse", json=request))
    changed = _data(
        client.put(
            library + "/chunk-config",
            json={**SMALLER_CONFIG, "target_tokens": 24},
        )
    )
    assert client.post(path + "/reparse", json=request).status_code == 409
    assert len(_data(client.get(path))["revisions"]) == 2
    retry = {**request, "expected_chunk_config_hash": changed["chunk_config_hash"]}
    updated = _data(client.post(path + "/reparse", json=retry))
    revisions = {
        item["id"]: item["status"] for item in _data(client.get(path))["revisions"]
    }
    assert revisions == {
        original["revision_id"]: "active",
        staged["revision_id"]: "inactive",
        updated["revision_id"]: "ready",
    }
    assert _cited_revision(client, library) == original["revision_id"]
    assert (
        client.post(
            library + "/reindex", json={"reparse_id": staged["reparse_id"]}
        ).status_code
        == 409
    )
    assert _rebuild(client, library, updated["reparse_id"])["status"] == "succeeded"
    assert _cited_revision(client, library) == updated["revision_id"]


@pytest.mark.parametrize("source_available", [False, True])
def test_reparse_requires_exact_retained_source(
    console: tuple[Client, str], db_session: Session, source_available: bool
) -> None:
    client, library = console
    original = _upload(client, library)
    assert _rebuild(client, library)["status"] == "succeeded"
    source = db_session.get(DocumentSourceContent, original["document_id"])
    assert source is not None
    if source_available:
        source.content = "Unrelated synthetic text with the old stored digest."
    else:
        db_session.delete(source)
    db_session.commit()

    path = f"/api/v1/admin/documents/{original['document_id']}"
    if not source_available:
        assert _data(client.get(path))["reparse_status"] == "source_unavailable"
    requested = _request_for_reparse(client, library, original)
    response = client.post(path + "/reparse", json=requested)
    assert response.status_code == 409
    assert len(_data(client.get(path))["revisions"]) == 1
    assert _cited_revision(client, library) == original["revision_id"]


@pytest.mark.parametrize("retirement", ["deactivate", "delete"])
def test_retirement_keeps_a_reparsed_revision_out_of_retrieval(
    console: tuple[Client, str], retirement: str
) -> None:
    client, library = console
    original = _upload(client, library)
    assert _rebuild(client, library)["status"] == "succeeded"
    path = f"/api/v1/admin/documents/{original['document_id']}"
    requested = _request_for_reparse(client, library, original)
    candidate = _data(client.post(path + "/reparse", json=requested))

    if retirement == "deactivate":
        _data(client.post(path + "/deactivate"))
    else:
        _data(client.delete(path))
    assert client.post(path + "/reparse", json=requested).status_code == 409
    assert _data(client.get(path))["reparse_status"] == "no_active_revision"
    assert _rebuild(client, library)["status"] == "succeeded"
    answer = _data(
        client.post(
            "/api/v1/query",
            json={
                "question": QUESTION,
                "knowledge_base_id": library.rsplit("/", 1)[-1],
            },
        )
    )
    assert answer["no_answer"] is True
    assert not answer["citations"]
    detail = _data(client.get(path))
    assert detail["document"]["active_revision_id"] is None
    revisions = {item["id"]: item["status"] for item in detail["revisions"]}
    assert revisions[candidate["revision_id"]] in {"inactive", "purged"}
    assert len(revisions) == 2


def test_failed_publication_preserves_old_answers_and_reuses_candidate(
    console: tuple[Client, str],
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    client, library = console
    library_id = library.rsplit("/", 1)[-1]
    original = _upload(client, library)
    assert _rebuild(client, library)["status"] == "succeeded"
    previous_index = _data(client.get(library))["active_index_version_id"]
    path = f"/api/v1/admin/documents/{original['document_id']}"
    requested = _request_for_reparse(client, library, original)
    candidate = _data(client.post(path + "/reparse", json=requested))

    class FailingProvider:
        dimensions = 8
        model_key = "fake-hash-v1"
        embedding_version = "fake-v1"

        def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
            raise EmbeddingProviderError("synthetic provider failure")

        def embed_query(self, text: str) -> list[float]:
            raise EmbeddingProviderError("synthetic provider failure")

    with session_factory() as db:
        indexing = DefaultIndexingService.create(
            db,
            settings=_console_settings(migrated_database),
            provider=FailingProvider(),
        )
        with pytest.raises(EmbeddingProviderError):
            indexing.build_index(library_id, reparse_id=candidate["reparse_id"])
        db.rollback()

    assert _data(client.get(library))["active_index_version_id"] == previous_index
    assert _cited_revision(client, library) == original["revision_id"]
    staged = next(
        item
        for item in _data(client.get(path))["revisions"]
        if item["id"] == candidate["revision_id"]
    )
    assert staged["status"] == "ready"
    assert staged["reparse_id"] == candidate["reparse_id"]
    assert _rebuild(client, library, candidate["reparse_id"])["status"] == "succeeded"
    assert _cited_revision(client, library) == candidate["revision_id"]


@pytest.fixture
def queued_rebuilds(
    console: tuple[Client, str],
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> tuple[Client, JobWorker]:
    client, _ = console
    settings = replace(_console_settings(migrated_database), jobs_sync=False)
    queued = cast(
        Client,
        TestClient(create_app(settings=settings, session_factory=session_factory)),
    )
    queued.headers["Authorization"] = client.headers["Authorization"]
    worker = JobWorker(
        session_factory, settings, "test-reparse-worker", poll_interval_seconds=0.01
    )
    return queued, worker


def test_withdraw_after_reverting_defaults_invalidates_queued_publication(
    console: tuple[Client, str],
    queued_rebuilds: tuple[Client, JobWorker],
) -> None:
    client, library = console
    queued, worker = queued_rebuilds
    original = _upload(client, library)
    assert _rebuild(client, library)["status"] == "succeeded"
    before = _data(client.get(library + "/chunk-config"))
    requested = _request_for_reparse(client, library, original)
    path = f"/api/v1/admin/documents/{original['document_id']}"
    staged = _data(client.post(path + "/reparse", json=requested))
    body = {"reparse_id": staged["reparse_id"]}
    job = _data(queued.post(library + "/reindex", json=body), status=202)
    assert (
        _data(queued.post(library + "/reindex", json=body), status=202)["id"]
        == job["id"]
    )

    _data(client.put(library + "/chunk-config", json=before["chunk_config"]))
    withdrawn = _data(client.post(path + f"/reparse/{staged['reparse_id']}/withdraw"))
    assert withdrawn == {"revision_id": staged["revision_id"], "status": "inactive"}
    assert client.post(library + "/reindex", json=body).status_code == 409

    _request_for_reparse(client, library, original)
    rearmed = _data(client.post(path + "/reparse", json=requested))
    assert rearmed["revision_id"] == staged["revision_id"]
    assert rearmed["reparse_id"] != staged["reparse_id"]
    assert worker.run_once()
    assert _data(client.get(f"/api/v1/admin/jobs/{job['id']}"))["status"] == "failed"
    assert _cited_revision(client, library) == original["revision_id"]
    assert _rebuild(client, library, rearmed["reparse_id"])["status"] == "succeeded"
    assert _cited_revision(client, library) == rearmed["revision_id"]


def test_publication_rechecks_candidate_after_embedding(
    console: tuple[Client, str],
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    client, library = console
    original = _upload(client, library)
    assert _rebuild(client, library)["status"] == "succeeded"
    prior_index = _data(client.get(library))["active_index_version_id"]
    request = _request_for_reparse(client, library, original)
    path = f"/api/v1/admin/documents/{original['document_id']}"
    candidate = _data(client.post(path + "/reparse", json=request))
    rearmed: list[str] = []

    def replace_approval_after_batch() -> None:
        if rearmed:
            return
        _data(client.post(path + f"/reparse/{candidate['reparse_id']}/withdraw"))
        new = _data(client.post(path + "/reparse", json=request))
        assert new["revision_id"] == candidate["revision_id"]
        rearmed.append(new["reparse_id"])

    with session_factory() as db:
        indexing = DefaultIndexingService.create(
            db, settings=_console_settings(migrated_database)
        )
        with pytest.raises(
            StaleIndexSnapshotError, match="candidate is no longer available"
        ):
            indexing.build_index(
                library.rsplit("/", 1)[-1],
                progress_callback=replace_approval_after_batch,
                reparse_id=candidate["reparse_id"],
            )
        db.rollback()

    assert rearmed and rearmed[0] != candidate["reparse_id"]
    assert _data(client.get(library))["active_index_version_id"] == prior_index
    assert _cited_revision(client, library) == original["revision_id"]
    assert _rebuild(client, library, rearmed[0])["status"] == "succeeded"
    assert _cited_revision(client, library) == candidate["revision_id"]
