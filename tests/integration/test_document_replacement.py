"""Stage and publish a replacement through the owned upload and index APIs."""

from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from docx import Document as WordDocument
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import Engine, event
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import create_app
from rag_anchor.auth.passwords import hash_password
from rag_anchor.config import Settings
from rag_anchor.db.models import Admin, Job
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.embeddings.fake import FakeEmbeddingProvider
from rag_anchor.embeddings.provider import EmbeddingProviderError
from rag_anchor.jobs.worker import JobWorker
from rag_anchor.sources.local_files import LocalFileSource

pytestmark = pytest.mark.integration

ADMIN = "/api/v1/admin"
LIBRARY = ADMIN + "/knowledge-bases/default"
EVALUATION = ADMIN + "/evaluation"


def data(response: Response, status: int = 200) -> Any:
    assert response.status_code == status, response.text
    return response.json()["data"]


@pytest.fixture
def console(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
    request: pytest.FixtureRequest,
) -> tuple[TestClient, JobWorker]:
    settings = Settings(
        database_url=migrated_database.database_url,
        embedding_dimensions=8,
        document_imports_enabled=bool(getattr(request, "param", False)),
        job_max_attempts=1,
        ready_check_ttl_seconds=0,
    )
    client = TestClient(create_app(settings=settings, session_factory=session_factory))
    token = data(
        client.post(
            "/api/v1/auth/bootstrap",
            json={
                "username": "replacement_admin",
                "password": "synthetic-test-password",
            },
        )
    )["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client, JobWorker(session_factory, settings, "replacement-test-worker")


def upload(
    client: TestClient,
    *,
    filename: str,
    content: bytes,
    knowledge_base_id: str = "default",
) -> Any:
    preview = data(
        client.post(
            ADMIN + "/document-previews",
            data={"knowledge_base_id": knowledge_base_id},
            files={"file": (filename, content)},
        )
    )
    return data(
        client.post(
            ADMIN + f"/document-previews/{preview['preview_id']}/commit",
            json={
                "content_hash": preview["content_hash"],
                "chunk_config_hash": preview["chunk_config_hash"],
            },
        )
    )


def run_job(client: TestClient, worker: JobWorker, response: Response) -> None:
    job = data(response, 202)
    assert worker.run_once()
    assert data(client.get(ADMIN + "/jobs/" + job["id"]))["status"] == "succeeded"


def replacement_path(document_id: str, knowledge_base_id: str = "default") -> str:
    return ADMIN + (
        f"/knowledge-bases/{knowledge_base_id}/documents/"
        f"{document_id}/replacement-imports"
    )


def request_replacement(
    client: TestClient,
    original: Any,
    content: bytes,
    *,
    request_key: str = "updated-copy",
    filename: str = "retention.md",
    expected_ready_revision_id: str | None = None,
    knowledge_base_id: str = "default",
) -> Response:
    fields = {
        "request_key": request_key,
        "expected_active_revision_id": original["revision_id"],
    }
    if expected_ready_revision_id is not None:
        fields["expected_ready_revision_id"] = expected_ready_revision_id
    return client.post(
        replacement_path(original["document_id"], knowledge_base_id),
        data=fields,
        files={"file": (filename, content)},
    )


def test_replacement_keeps_document_and_historical_citation_through_publication(
    console: tuple[TestClient, JobWorker],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, worker = console
    original = upload(
        client,
        filename="retention.md",
        content=(
            b"# Retention policy\n\n"
            b"orbitalretention records remain available for 14 days."
        ),
    )
    unrelated = upload(
        client,
        filename="inventory.txt",
        content=b"harborinventory contains the synthetic station code ZEBRA.",
    )
    run_job(client, worker, client.post(LIBRARY + "/reindex"))
    document = ADMIN + f"/documents/{original['document_id']}"

    def query(question: str) -> Any:
        return data(
            client.post(
                "/api/v1/query",
                json={"question": question, "knowledge_base_id": "default", "top_k": 1},
            )
        )["citations"][0]

    original_citation = query("orbitalretention records remain available")
    assert "14 days" in original_citation["snippet"]
    unrelated_citation = query(
        "harborinventory contains the synthetic station code ZEBRA"
    )
    assert unrelated_citation["document_id"] == unrelated["document_id"]

    accepted = data(
        request_replacement(
            client,
            original,
            b"# Updated handbook\n\n"
            b"orbitalretention records remain available for 30 days.",
        ),
        202,
    )
    import_path = ADMIN + "/document-imports/" + accepted["import_id"]
    assert worker.run_once()
    preview = data(client.get(import_path))
    assert preview["status"] == "preview_ready"
    assert "30 days" in data(client.get(import_path + "/chunks"))["items"][0]["content"]
    assert query("orbitalretention records remain available") == original_citation

    body = {"preview_fingerprint": preview["preview_fingerprint"]}
    staged = data(client.post(import_path + "/commit", json=body))
    assert data(client.post(import_path + "/commit", json=body)) == staged
    assert staged["document_id"] == original["document_id"]
    assert staged["revision_id"] != original["revision_id"]
    assert data(client.get(LIBRARY + "/documents"))["total"] == 2

    run_job(client, worker, client.post(LIBRARY + "/reindex"))
    assert query("orbitalretention records remain available") == original_citation
    assert (
        data(client.get(document))["document"]["ready_revision_id"]
        == staged["revision_id"]
    )

    submitted = client.post(
        document + "/publish-index", json={"revision_id": staged["revision_id"]}
    )
    failed_job = data(submitted, 202)

    def fail_embeddings(
        _provider: FakeEmbeddingProvider, _texts: Sequence[str]
    ) -> list[list[float]]:
        raise EmbeddingProviderError("synthetic publication failure")

    with monkeypatch.context() as failure:
        failure.setattr(FakeEmbeddingProvider, "embed_documents", fail_embeddings)
        assert worker.run_once()

    assert data(client.get(ADMIN + "/jobs/" + failed_job["id"]))["status"] == "failed"
    assert query("orbitalretention records remain available") == original_citation
    assert (
        query("harborinventory contains the synthetic station code ZEBRA")
        == unrelated_citation
    )

    run_job(
        client,
        worker,
        client.post(
            document + "/publish-index", json={"revision_id": staged["revision_id"]}
        ),
    )
    updated = query("orbitalretention records remain available")
    assert updated["document_id"] == original["document_id"]
    assert updated["chunk_id"] != original_citation["chunk_id"]
    assert "30 days" in updated["snippet"]
    assert (
        query("harborinventory contains the synthetic station code ZEBRA")
        == unrelated_citation
    )
    location = data(
        client.get(
            LIBRARY
            + f"/documents/{original['document_id']}"
            + f"/chunks/{original_citation['chunk_id']}"
        )
    )
    assert location["revision_id"] == original["revision_id"]

    different_format = data(
        request_replacement(
            client,
            staged,
            b"# Updated handbook\n\n"
            b"orbitalretention records remain available for 30 days.",
            filename="retention.txt",
            request_key="different-format",
        ),
        202,
    )
    assert worker.run_once()
    new_format = ADMIN + "/document-imports/" + different_format["import_id"]
    fingerprint = data(client.get(new_format))["preview_fingerprint"]
    format_draft = data(
        client.post(new_format + "/commit", json={"preview_fingerprint": fingerprint})
    )
    assert format_draft["revision_id"] != staged["revision_id"]
    viewed = data(
        client.get(ADMIN + f"/revisions/{format_draft['revision_id']}/chunks")
    )
    assert "# Updated handbook" in viewed["items"][0]["content"]
    run_job(
        client,
        worker,
        client.post(
            document + "/publish-index",
            json={"revision_id": format_draft["revision_id"]},
        ),
    )

    config = data(
        client.put(
            LIBRARY + "/chunk-config",
            json={
                "target_tokens": 40,
                "overlap_tokens": 4,
                "min_tokens": 8,
                "max_tokens": 48,
                "strategy": "structure",
            },
        )
    )
    reparsed = data(
        client.post(
            document + "/reparse",
            json={
                "expected_active_revision_id": format_draft["revision_id"],
                "expected_chunk_config_hash": config["chunk_config_hash"],
            },
        )
    )
    chunks = data(client.get(ADMIN + f"/revisions/{reparsed['revision_id']}/chunks"))
    assert "30 days" in chunks["items"][0]["content"]


@pytest.mark.parametrize("console", [True], indirect=True)
def test_replacement_is_owned_scoped_and_rechecks_conflicting_confirmations(
    console: tuple[TestClient, JobWorker],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, worker = console
    original = upload(
        client, filename="policies.txt", content=b"Samples were retained for 14 days."
    )
    document_id = original["document_id"]
    run_job(client, worker, client.post(LIBRARY + "/reindex"))
    path = replacement_path(document_id)
    route = client.get("/openapi.json").json()["paths"][
        "/api/v1/admin/knowledge-bases/{knowledge_base_id}/documents/"
        "{document_id}/replacement-imports"
    ]["post"]
    assert route["security"] == [{"Bearer": []}]
    assert {401, 404, 409, 413, 422}.issubset(
        {int(status) for status in route["responses"]}
    )
    with TestClient(client.app) as anonymous:
        assert (
            anonymous.post(
                path,
                data={
                    "request_key": "no-admin",
                    "expected_active_revision_id": original["revision_id"],
                },
                files={"file": ("policies.txt", b"Updated version.")},
            ).status_code
            == 401
        )

    other_kb = data(client.post(ADMIN + "/knowledge-bases", json={"name": "Other"}))
    wrong_library = path.replace("/default/", f"/{other_kb['id']}/")
    wrong = client.post(
        wrong_library,
        data={
            "request_key": "wrong-library",
            "expected_active_revision_id": original["revision_id"],
        },
        files={"file": ("policies.txt", b"Updated version.")},
    )
    assert wrong.status_code == 404
    too_large = client.post(
        path,
        data={
            "request_key": "oversize",
            "expected_active_revision_id": original["revision_id"],
        },
        files={
            "file": ("policies.txt", b"x" * (worker.settings.preview_max_bytes + 1))
        },
    )
    assert too_large.status_code == 413

    office_doc = WordDocument()
    office_doc.add_paragraph("Samples were retained for 30 days.")
    binary = BytesIO()
    office_doc.save(binary)

    def prepare(
        content: bytes, name: str, key: str, ready: str | None = None
    ) -> tuple[str, str]:
        response = request_replacement(
            client,
            original,
            content,
            filename=name,
            request_key=key,
            expected_ready_revision_id=ready,
        )
        value = data(response, 202)
        import_path = ADMIN + "/document-imports/" + value["import_id"]
        assert worker.run_once()
        info = data(client.get(import_path))
        assert info["status"] == "preview_ready"
        return import_path, info["preview_fingerprint"]

    office, word_fingerprint = prepare(binary.getvalue(), "new.docx", "word")
    text, text_fingerprint = prepare(
        b"Samples were retained for 60 days.", "new.txt", "text"
    )
    replayed = data(
        request_replacement(
            client, original, binary.getvalue(), filename="new.docx", request_key="word"
        ),
        202,
    )
    assert office.endswith(replayed["import_id"])

    chunks = data(client.get(office + "/chunks"))["items"]
    assert chunks[0]["source_location"]["kind"] == "docx"
    first = data(
        client.post(office + "/commit", json={"preview_fingerprint": word_fingerprint})
    )
    stale = data(
        client.post(text + "/commit", json={"preview_fingerprint": text_fingerprint}),
        409,
    )
    assert stale["reason"] == "replacement_changed"

    scope = ADMIN + "/documents/" + document_id
    started, release = Event(), Event()
    embed = FakeEmbeddingProvider.embed_documents

    def pause_first(
        provider: FakeEmbeddingProvider, texts: Sequence[str]
    ) -> list[list[float]]:
        if any("30 days" in value for value in texts):
            started.set()
            assert release.wait(10)
        return embed(provider, texts)

    job = data(
        client.post(
            scope + "/publish-index", json={"revision_id": first["revision_id"]}
        ),
        202,
    )
    monkeypatch.setattr(FakeEmbeddingProvider, "embed_documents", pause_first)
    running = JobWorker(worker.session_factory, worker.settings, "publication-review")
    with ThreadPoolExecutor(max_workers=1) as executor:
        task = executor.submit(running.run_once)
        try:
            assert started.wait(6)
            fresh, fingerprint = prepare(
                b"Samples were retained for 60 days.",
                "new.txt",
                "fresh",
                ready=first["revision_id"],
            )
            newer = data(
                client.post(
                    fresh + "/commit", json={"preview_fingerprint": fingerprint}
                )
            )
            repeated, fingerprint = prepare(
                binary.getvalue(),
                "new.docx",
                "repeated",
                ready=newer["revision_id"],
            )
            newest = data(
                client.post(
                    repeated + "/commit", json={"preview_fingerprint": fingerprint}
                )
            )
        finally:
            release.set()
        assert task.result(timeout=12)

    assert newest["document_id"] == first["document_id"] == document_id
    assert newest["revision_id"] != first["revision_id"]
    assert data(client.get(ADMIN + "/jobs/" + job["id"]))["status"] == "failed"
    detail = data(client.get(scope))
    assert detail["document"]["active_revision_id"] == original["revision_id"]
    assert detail["document"]["ready_revision_id"] == newest["revision_id"]
    before = {revision["id"]: revision["status"] for revision in detail["revisions"]}
    assert before[first["revision_id"]] == "inactive"


def stage_replacement(
    client: TestClient,
    worker: JobWorker,
    original: Any,
    content: bytes,
    *,
    filename: str,
    request_key: str = "updated-copy",
    knowledge_base_id: str = "default",
) -> Any:
    accepted = data(
        request_replacement(
            client,
            original,
            content,
            filename=filename,
            request_key=request_key,
            knowledge_base_id=knowledge_base_id,
        ),
        202,
    )
    assert worker.run_once()
    path = ADMIN + "/document-imports/" + accepted["import_id"]
    fingerprint = data(client.get(path))["preview_fingerprint"]
    return data(
        client.post(path + "/commit", json={"preview_fingerprint": fingerprint})
    )


def evaluation_upload(
    client: TestClient, *, title: str, evidence: str, preview: bool = False
) -> Response:
    sample = (
        "case_id,question,ground_truth,expected_document,evidence_anchor,"
        "expected_no_answer\n"
        f"Q1,How long are archives kept?,14 days,{title},{evidence},否\n"
    ).encode()
    return client.post(
        EVALUATION + "/datasets" + ("/validate" if preview else ""),
        data={"source_knowledge_base_id": "default", "name": "Archive evaluation"},
        files={"file": ("evaluation.csv", sample, "text/csv")},
    )


@pytest.mark.parametrize("downgrade_to", ["20261202_0025", "20261202_0026"])
def test_replacement_keeps_format_and_annotation_after_schema_round_trip(
    console: tuple[TestClient, JobWorker],
    monkeypatch: pytest.MonkeyPatch,
    downgrade_to: str,
) -> None:
    client, worker = console
    content = b"# Archive handbook\n\nArchives are kept for 14 days."
    original = upload(client, filename="archive.md", content=content)
    run_job(client, worker, client.post(LIBRARY + "/reindex"))
    original_config = data(client.get(LIBRARY + "/chunk-config"))["chunk_config"]
    data(
        client.put(
            LIBRARY + "/chunk-config",
            json={
                "target_tokens": 40,
                "overlap_tokens": 4,
                "min_tokens": 8,
                "max_tokens": 48,
                "strategy": "structure",
            },
        )
    )
    active = stage_replacement(
        client, worker, original, content, filename="archive.txt"
    )
    doc_path = ADMIN + "/documents/" + original["document_id"]
    run_job(
        client,
        worker,
        client.post(
            doc_path + "/publish-index", json={"revision_id": active["revision_id"]}
        ),
    )
    dataset = data(
        evaluation_upload(
            client, title="Archive handbook", evidence="Archives are kept for 14 days."
        ),
        201,
    )
    cases_path = (
        f"{EVALUATION}/datasets/{dataset['id']}/versions/"
        f"{dataset['latest_version']['id']}/cases"
    )
    before = data(client.get(cases_path))["items"][0]
    assert before["status"] == "available"
    replay = data(
        request_replacement(client, original, content, filename="archive.txt"), 202
    )
    receipt_path = ADMIN + "/document-imports/" + replay["import_id"]
    original_receipt = data(client.get(receipt_path))
    assert original_receipt["replacement"]["document_id"] == original["document_id"]

    candidate = stage_replacement(
        client,
        worker,
        active,
        b"A later edition of the archive handbook.",
        filename="archive.txt",
        request_key="unpublished",
    )

    preview_import = data(
        request_replacement(
            client,
            active,
            b"Not confirmed.",
            filename="archive.txt",
            request_key="unconfirmed",
            expected_ready_revision_id=candidate["revision_id"],
        ),
        202,
    )
    assert worker.run_once()
    preview_path = ADMIN + "/document-imports/" + preview_import["import_id"]
    unconfirmed = data(client.get(preview_path))
    assert unconfirmed["status"] == "preview_ready"

    parsing_import = data(
        request_replacement(
            client,
            active,
            b"Interrupted parser.",
            filename="archive.txt",
            request_key="running",
            expected_ready_revision_id=candidate["revision_id"],
        ),
        202,
    )
    with worker.session_factory.begin() as session:
        job = session.get(Job, parsing_import["job_id"])
        assert job is not None
        job.status = "running"
        job.worker_id = "worker-before-rollback"

    with monkeypatch.context() as context:
        # Alembic's environment resolves Settings from the process, not TestClient.
        context.setattr("rag_anchor.config.get_settings", lambda: worker.settings)
        config = Config()
        migrations = Path(__file__).resolve().parents[2] / "alembic"
        config.set_main_option("script_location", str(migrations))
        try:
            command.downgrade(config, downgrade_to)
        finally:
            command.upgrade(config, "head")

    restored_preview = data(client.get(preview_path))
    assert restored_preview["replacement"] == unconfirmed["replacement"]
    assert restored_preview["status"] == (
        "cancelled" if downgrade_to == "20261202_0025" else "preview_ready"
    )
    if restored_preview["status"] == "cancelled":
        assert restored_preview["receipt"] is None
        assert restored_preview["preview_fingerprint"] is None
        assert (
            client.post(
                preview_path + "/commit",
                json={"preview_fingerprint": unconfirmed["preview_fingerprint"]},
            ).status_code
            == 409
        )

    parsing_path = ADMIN + "/document-imports/" + parsing_import["import_id"]
    expected_state = "cancelled" if downgrade_to == "20261202_0025" else "parsing"
    assert data(client.get(parsing_path))["status"] == expected_state
    job_path = ADMIN + "/jobs/" + parsing_import["job_id"]
    assert data(client.get(job_path))["status"] == (
        "cancelled" if expected_state == "cancelled" else "running"
    )

    assert data(client.get(cases_path))["items"][0] == before
    restored_receipt = data(client.get(receipt_path))
    assert restored_receipt["receipt"] == original_receipt["receipt"]
    assert restored_receipt["replacement"] == original_receipt["replacement"]
    detail = data(client.get(doc_path))
    assert detail["document"]["active_revision_id"] == active["revision_id"]
    assert detail["document"]["ready_revision_id"] is None
    assert {revision["id"]: revision["status"] for revision in detail["revisions"]}[
        candidate["revision_id"]
    ] == "inactive"
    defaults = data(client.put(LIBRARY + "/chunk-config", json=original_config))
    reparsed = data(
        client.post(
            doc_path + "/reparse",
            json={
                "expected_active_revision_id": active["revision_id"],
                "expected_chunk_config_hash": defaults["chunk_config_hash"],
            },
        )
    )
    assert reparsed["revision_id"] != original["revision_id"]
    chunks = data(client.get(ADMIN + f"/revisions/{reparsed['revision_id']}/chunks"))
    assert "# Archive handbook" in chunks["items"][0]["content"]


def test_existing_evaluation_accepts_same_markdown_but_rejects_a_format_change(
    console: tuple[TestClient, JobWorker],
) -> None:
    client, worker = console
    content = b"# Archive handbook\n\nArchives are kept for 14 days."
    original = upload(client, filename="archive.md", content=content)
    run_job(client, worker, client.post(LIBRARY + "/reindex"))
    dataset = data(
        evaluation_upload(
            client, title="Archive handbook", evidence="Archives are kept for 14 days."
        ),
        201,
    )
    inputs = {
        "dataset_id": dataset["id"],
        "dataset_version_id": dataset["latest_version"]["id"],
        "knowledge_base_id": "default",
    }
    preflight = EVALUATION + "/preflight"
    data(client.post(preflight, json=inputs))
    path = ADMIN + "/documents/" + original["document_id"] + "/publish-index"

    same = stage_replacement(
        client, worker, original, content, filename="archive.markdown"
    )
    run_job(
        client, worker, client.post(path, json={"revision_id": same["revision_id"]})
    )
    data(client.post(preflight, json=inputs))

    plain = stage_replacement(
        client, worker, same, content, filename="archive.txt", request_key="plain"
    )
    run_job(
        client, worker, client.post(path, json={"revision_id": plain["revision_id"]})
    )
    failure = data(client.post(preflight, json=inputs), 409)
    assert failure["reason"] == "evaluation_expected_document_unresolved"


def test_evaluation_preview_resolves_original_markdown_headings_in_replacement(
    console: tuple[TestClient, JobWorker],
) -> None:
    client, worker = console
    content = b"# Archive handbook\n\n## Retention\n\nArchives are kept for 14 days."
    original = upload(client, filename="archive.md", content=content)
    run_job(client, worker, client.post(LIBRARY + "/reindex"))
    new = stage_replacement(client, worker, original, content, filename="archive.md")
    path = ADMIN + "/documents/" + original["document_id"] + "/publish-index"
    run_job(client, worker, client.post(path, json={"revision_id": new["revision_id"]}))

    data(
        evaluation_upload(
            client,
            title="Archive handbook",
            evidence="## Retention Archives are kept for 14 days.",
            preview=True,
        )
    )


def test_document_detail_returns_consistent_versions_during_confirmation(
    console: tuple[TestClient, JobWorker], engine: Engine
) -> None:
    client, worker = console
    original = upload(
        client, filename="archive.txt", content=b"Archives are kept for 14 days."
    )
    run_job(client, worker, client.post(LIBRARY + "/reindex"))
    accepted = data(
        request_replacement(
            client, original, b"Archives are kept for 30 days.", filename="archive.txt"
        ),
        202,
    )
    assert worker.run_once()
    import_path = ADMIN + "/document-imports/" + accepted["import_id"]
    fingerprint = data(client.get(import_path))["preview_fingerprint"]
    committed: dict[str, Any] = {}
    publishing = False

    def confirm_after_version_read(
        _connection: object, _cursor: object, statement: str, *_: object
    ) -> None:
        nonlocal publishing
        if publishing or not statement.lstrip().startswith("SELECT"):
            return
        if "document_revisions" in statement:
            publishing = True
            committed.update(
                data(
                    client.post(
                        import_path + "/commit",
                        json={"preview_fingerprint": fingerprint},
                    )
                )
            )

    path = ADMIN + "/documents/" + original["document_id"]
    # Commit through the API once PostgreSQL has taken the detail read snapshot.
    event.listen(engine, "after_cursor_execute", confirm_after_version_read)
    try:
        snapshot = data(client.get(path))
    finally:
        event.remove(engine, "after_cursor_execute", confirm_after_version_read)
    assert committed
    assert snapshot["document"]["ready_revision_id"] is None
    assert [row["id"] for row in snapshot["revisions"]] == [original["revision_id"]]
    refreshed = data(client.get(path))
    assert refreshed["document"]["ready_revision_id"] == committed["revision_id"]
    assert committed["revision_id"] in {row["id"] for row in refreshed["revisions"]}


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"Archive handbook\xff", "invalid_text_encoding"),
        ("Archive handbook".encode("utf-16"), "invalid_text_encoding"),
        ("Archive handbook".encode("utf-32"), "invalid_text_encoding"),
        (b"Archive handbook\x00", "invalid_document"),
    ],
)
def test_replacement_status_distinguishes_invalid_encoding_from_binary_input(
    console: tuple[TestClient, JobWorker], content: bytes, reason: str
) -> None:
    client, worker = console
    original = upload(client, filename="archive.txt", content=b"Original handbook")
    run_job(client, worker, client.post(LIBRARY + "/reindex"))
    accepted = data(
        request_replacement(client, original, content, filename="archive.txt"), 202
    )
    assert worker.run_once()
    status = data(client.get(ADMIN + "/document-imports/" + accepted["import_id"]))
    assert status["status"] == "failed"
    assert status["failure_reason"] == reason
    assert status["filename"] == "archive.txt"


@pytest.mark.parametrize("newline", [b"\r\n", b"\r"], ids=["crlf", "cr"])
def test_evaluation_matches_a_synced_text_to_the_same_uploaded_replacement(
    console: tuple[TestClient, JobWorker],
    db_session: Session,
    tmp_path: Path,
    newline: bytes,
) -> None:
    client, worker = console
    content = b"# Archive handbook\n\nArchives are kept for 14 days."
    original_bytes = content.replace(b"\n", newline)
    (tmp_path / "archive.md").write_bytes(original_bytes)
    (source,) = LocalFileSource(tmp_path).load_documents()
    DefaultIngestionService.create(db_session).ingest(source, "default")
    db_session.commit()
    run_job(client, worker, client.post(LIBRARY + "/reindex"))
    dataset = data(
        evaluation_upload(
            client, title=source.title, evidence="Archives are kept for 14 days."
        ),
        201,
    )
    target = data(client.post(ADMIN + "/knowledge-bases", json={"name": "Target copy"}))
    library = ADMIN + "/knowledge-bases/" + target["id"]
    initial = upload(
        client, filename="archive.md", content=content, knowledge_base_id=target["id"]
    )
    run_job(client, worker, client.post(library + "/reindex"))
    inputs = {
        "dataset_id": dataset["id"],
        "dataset_version_id": dataset["latest_version"]["id"],
        "knowledge_base_id": target["id"],
    }
    preflight = EVALUATION + "/preflight"
    data(client.post(preflight, json=inputs))
    replacement = stage_replacement(
        client,
        worker,
        initial,
        original_bytes,
        filename="archive.md",
        knowledge_base_id=target["id"],
    )
    run_job(
        client,
        worker,
        client.post(
            ADMIN + "/documents/" + initial["document_id"] + "/publish-index",
            json={"revision_id": replacement["revision_id"]},
        ),
    )
    data(client.post(preflight, json=inputs))


def test_replacement_author_can_find_original_request_after_retirement(
    console: tuple[TestClient, JobWorker],
) -> None:
    client, worker = console
    original = upload(client, filename="archive.md", content=b"Original archive.")
    run_job(client, worker, client.post(LIBRARY + "/reindex"))
    accepted = data(request_replacement(client, original, b"Replacement archive."), 202)
    doc_path = ADMIN + "/documents/" + original["document_id"]
    data(client.post(doc_path + "/deactivate"))
    lookup = replacement_path(original["document_id"])
    query = {"request_key": "updated-copy"}
    result = client.get(lookup, params=query)
    assert data(result) == accepted
    assert result.headers["Cache-Control"] == "no-store"
    missing = client.get(lookup, params={"request_key": "other-key"})
    assert missing.status_code == 404
    assert missing.headers["Cache-Control"] == "no-store"
    assert client.get(lookup, params={"request_key": "bad!"}).status_code == 422
    openapi = client.get("/openapi.json").json()
    lookup_contract = openapi["paths"][
        "/api/v1/admin/knowledge-bases/{knowledge_base_id}/documents/"
        "{document_id}/replacement-imports"
    ]["get"]
    assert lookup_contract["security"] == [{"Bearer": []}]
    assert {"200", "401", "404", "422"} <= set(lookup_contract["responses"])
    schemas = openapi["components"]["schemas"]
    for status, response_type in (
        ("200", "ImportAcceptedData"),
        ("422", "ValidationErrorData"),
    ):
        envelope = lookup_contract["responses"][status]["content"]["application/json"][
            "schema"
        ]
        envelope_class = envelope["$ref"].rsplit("/", 1)[1]
        fields = schemas[envelope_class]["properties"]
        assert {"$ref": f"#/components/schemas/{response_type}"} in fields["data"][
            "anyOf"
        ]
    assert "errors" in schemas["ValidationErrorData"]["properties"]
    assert any(
        p["name"] == "request_key" and p["in"] == "query" and p["required"]
        for p in lookup_contract["parameters"]
    )
    assert (
        client.get(replacement_path("other-document"), params=query).status_code == 404
    )
    assert (
        client.get(
            replacement_path(original["document_id"], "other-kb"), params=query
        ).status_code
        == 404
    )
    anonymous = TestClient(client.app)
    assert anonymous.get(lookup, params=query).status_code == 401
    with worker.session_factory.begin() as session:
        session.add(
            Admin(
                id="another-replacement-author",
                username="other_replacement_author",
                password_hash=hash_password("synthetic-other-password"),
            )
        )
    other = TestClient(client.app)
    auth = data(
        other.post(
            "/api/v1/auth/login",
            json={
                "username": "other_replacement_author",
                "password": "synthetic-other-password",
            },
        )
    )
    other.headers["Authorization"] = f"Bearer {auth['token']}"
    assert other.get(lookup, params=query).status_code == 404
    assert (
        request_replacement(
            client, original, b"No new upload.", request_key="new-write"
        ).status_code
        == 409
    )

    path = ADMIN + "/jobs/" + accepted["job_id"]
    assert data(client.get(path))["status"] == "pending"


@pytest.mark.parametrize("operation", ["publish", "retire"])
def test_detail_keeps_consistent_snapshot_during_version_change(
    console: tuple[TestClient, JobWorker], engine: Engine, operation: str
) -> None:
    client, worker = console
    a = upload(client, filename="archive.md", content=b"Archives are kept for 14 days.")
    run_job(client, worker, client.post(LIBRARY + "/reindex"))
    path = ADMIN + "/documents/" + a["document_id"]
    before = data(client.get(path))
    next_revision = stage_replacement(
        client,
        worker,
        a,
        b"Archives are kept for 21 days.",
        filename="archive.md",
    )
    published = False

    def publish_after_revision_read(
        _connection: object, _cursor: object, statement: str, *_: object
    ) -> None:
        nonlocal published
        if (
            published
            or not statement.lstrip().startswith("SELECT")
            or "document_revisions" not in statement
        ):
            return
        published = True
        if operation == "retire":
            data(client.post(path + "/deactivate"))
        else:
            run_job(
                client,
                worker,
                client.post(
                    path + "/publish-index",
                    json={"revision_id": next_revision["revision_id"]},
                ),
            )

    event.listen(engine, "after_cursor_execute", publish_after_revision_read)
    try:
        snapshot = data(client.get(path))
    finally:
        event.remove(engine, "after_cursor_execute", publish_after_revision_read)
    assert published
    assert snapshot["document"]["active_revision_id"] == a["revision_id"]
    assert snapshot["document"]["ready_revision_id"] == next_revision["revision_id"]
    assert snapshot["active_index_version_id"] == before["active_index_version_id"]
    assert snapshot["active_index_status"] == before["active_index_status"] == "active"
    assert snapshot["reparse_status"] == before["reparse_status"] == "available"
    current = data(client.get(path))
    if operation == "retire":
        assert current["reparse_status"] == "no_active_revision"
        assert current["document"]["retirement_status"] == "inactive"
    else:
        assert current["active_index_version_id"] != snapshot["active_index_version_id"]


def test_evaluation_checks_original_markdown_and_previously_supported_body(
    console: tuple[TestClient, JobWorker],
) -> None:
    client, worker = console
    a = upload(
        client,
        filename="archive.md",
        content=b"# Archive handbook\n\nOriginal archive.",
    )
    run_job(client, worker, client.post(LIBRARY + "/reindex"))
    content = (
        b"# Archive handbook\n\n## Retention\n\nKeep records for 14 days.\n\n"
        b"## Cleanup\n\nDelete them automatically."
    )
    b = stage_replacement(client, worker, a, content, filename="archive.md")
    doc_path = ADMIN + "/documents/" + a["document_id"]
    run_job(
        client,
        worker,
        client.post(
            doc_path + "/publish-index", json={"revision_id": b["revision_id"]}
        ),
    )
    for anchor in (
        "## Retention Keep records for 14 days.",
        "Keep records for 14 days. Delete them automatically.",
    ):
        data(
            evaluation_upload(
                client, title="Archive handbook", evidence=anchor, preview=True
            )
        )


def test_identical_markdown_stays_comparable_across_replacement(
    console: tuple[TestClient, JobWorker],
) -> None:
    client, worker = console
    settings = replace(worker.settings, evaluation_enabled=True)
    eval_worker = JobWorker(
        worker.session_factory, settings, "replacement-eval", role="evaluation"
    )
    eval_client = TestClient(
        create_app(settings=settings, session_factory=worker.session_factory)
    )
    eval_client.headers["Authorization"] = client.headers["Authorization"]
    assert not eval_worker.run_once()

    def evaluate(dataset: Any, key: str, knowledge_base_id: str = "default") -> str:
        params = {
            "dataset_id": dataset["id"],
            "dataset_version_id": dataset["latest_version"]["id"],
            "knowledge_base_id": knowledge_base_id,
            "top_k": 1,
        }
        preflight = data(eval_client.post(EVALUATION + "/preflight", json=params))
        run = data(
            eval_client.post(
                EVALUATION + "/runs",
                json={
                    **params,
                    "preflight_digest": preflight["preflight_digest"],
                    "submission_key": key,
                },
            ),
            202,
        )
        assert eval_worker.run_once()
        return run["run_id"]

    content = b"# Archive handbook\n\nArchives are kept for 14 days."
    a = upload(client, filename="archive.md", content=content)
    run_job(client, worker, client.post(LIBRARY + "/reindex"))
    dataset = data(
        evaluation_upload(
            client,
            title="Archive handbook",
            evidence="Archives are kept for 14 days.",
        ),
        201,
    )
    baseline = evaluate(dataset, "before")
    data(
        client.put(
            LIBRARY + "/chunk-config",
            json={
                "target_tokens": 40,
                "overlap_tokens": 4,
                "min_tokens": 8,
                "max_tokens": 48,
                "strategy": "structure",
            },
        )
    )

    def publish(target: Any, library: str) -> None:
        newer = stage_replacement(
            client,
            worker,
            target,
            content.replace(b"\n", b"\r\n"),
            filename="archive.markdown",
            knowledge_base_id=library,
        )
        path = ADMIN + "/documents/" + target["document_id"] + "/publish-index"
        run_job(
            client,
            worker,
            client.post(path, json={"revision_id": newer["revision_id"]}),
        )

    publish(a, "default")
    same = evaluate(dataset, "after")
    report = data(
        eval_client.get(
            EVALUATION + "/compare",
            params={
                "baseline_run_id": baseline,
                "candidate_run_id": same,
            },
        )
    )
    assert report["kind"] == "controlled"
    assert report["reasons"] == []
    assert report["metrics"]["document_hit"]["delta"] == 0
    assert report["documents"][0]["configuration_changed"]

    mirror = data(client.post(ADMIN + "/knowledge-bases", json={"name": "Mirror"}))[
        "id"
    ]
    other = upload(
        client, filename="archive.md", content=content, knowledge_base_id=mirror
    )
    run_job(
        client, worker, client.post(ADMIN + "/knowledge-bases/" + mirror + "/reindex")
    )
    publish(other, mirror)
    across = evaluate(dataset, "across", mirror)
    cross = data(
        eval_client.get(
            EVALUATION + "/compare",
            params={
                "baseline_run_id": baseline,
                "candidate_run_id": across,
            },
        )
    )
    assert cross["reasons"] == ["cross_library_observation"]
    assert len(cross["documents"]) == 1
    assert cross["documents"][0]["baseline"] and cross["documents"][0]["candidate"]
