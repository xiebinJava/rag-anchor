"""Run OCR previews through the admin API and the durable import worker."""

from __future__ import annotations

import asyncio
import hashlib
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import cast

import pytest
from fastapi.testclient import TestClient
from httpx import Client
from sqlalchemy.orm import Session, sessionmaker
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from rag_anchor.app import create_app
from rag_anchor.auth.passwords import hash_password
from rag_anchor.config import get_settings
from rag_anchor.db.models import Admin, DocumentImport, DocumentRevisionInput, Job
from tests.integration.test_document_import import IMPORTS, make_pdf, run_worker
from tests.integration.test_pdf_ocr_worker import ENGINE_VERSION, serve_ocr

pytestmark = pytest.mark.integration


@pytest.fixture
def ocr_http(
    db_session: Session,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Client, dict[str, str]]:
    del db_session
    monkeypatch.setenv("RAG_ANCHOR_DOCUMENT_IMPORTS_ENABLED", "1")
    monkeypatch.setenv("RAG_ANCHOR_PDF_OCR_ENABLED", "1")
    client = cast(
        Client,
        TestClient(
            create_app(settings=get_settings(), session_factory=session_factory)
        ),
    )
    login = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "ocr-test", "password": "local-ocr-test-1"},
    )
    assert login.status_code == 200
    return client, {"Authorization": f"Bearer {login.json()['data']['token']}"}


def submit_pdf(
    client: Client, headers: dict[str, str], name: str, source: bytes
) -> str:
    accepted = client.post(
        f"{IMPORTS}/file",
        headers=headers,
        data={"knowledge_base_id": "default", "request_key": name},
        files={"file": (f"{name}.pdf", source)},
    )
    assert accepted.status_code == 202, accepted.json()
    return f"{IMPORTS}/{accepted.json()['data']['import_id']}"


def test_mixed_pdf_shows_progress_and_partial_page_evidence(
    ocr_http: tuple[Client, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, headers = ocr_http
    source = make_pdf("Native first page", None, None, scanned=frozenset({2, 3}))
    copy = make_pdf(
        "Native first page", "Recognized B-120", None, scanned=frozenset({3})
    )
    seen = Event()
    finish = Event()

    async def reply(request: Request) -> Response:
        assert request.headers["X-OCR-Pages"] == "2,3"
        assert await request.body() == source
        seen.set()
        assert await asyncio.to_thread(finish.wait, 10)
        return Response(
            copy, media_type="application/pdf", headers={"X-OCR-Engine": ENGINE_VERSION}
        )

    capabilities = client.get(
        f"{IMPORTS}/capabilities",
        params={"knowledge_base_id": "default"},
        headers=headers,
    )
    assert capabilities.json()["data"]["pdf_ocr_enabled"] is True
    path = submit_pdf(client, headers, "mixed", source)
    monkeypatch.setenv("RAG_ANCHOR_PDF_OCR_ENABLED", "0")
    with serve_ocr(
        Starlette(routes=[Route("/ocr", reply, methods=["POST"])])
    ) as socket:
        monkeypatch.setenv("RAG_ANCHOR_PDF_OCR_SOCKET", socket)
        with subprocess.Popen(
            [sys.executable, "-m", "rag_anchor.jobs.worker", "--once"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as worker:
            try:
                assert seen.wait(10)
                processing = client.get(path, headers=headers).json()["data"]
                assert processing["status"] == "parsing"
                assert processing["processing_phase"] == "ocr"
            finally:
                finish.set()
            assert worker.wait(timeout=10) == 0

    preview = client.get(path, headers=headers).json()["data"]
    assert preview["status"] == "preview_ready"
    assert preview["pdf_ocr"] == {
        "engine": ENGINE_VERSION,
        "candidate_pages": [2, 3],
        "recognized_pages": [2],
        "unread_pages": [3],
    }
    assert preview["has_searchable_pdf"] is True
    assert preview["processing_phase"] is None
    chunks = client.get(f"{path}/chunks", headers=headers).json()["data"]["items"]
    matching = next(chunk for chunk in chunks if "Recognized B-120" in chunk["content"])
    assert matching["source_location"]["page_end"] == 2
    assert submit_pdf(client, headers, "mixed", source) == path


def test_native_pdf_can_be_previewed_without_ocr_worker(
    ocr_http: tuple[Client, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, headers = ocr_http
    monkeypatch.delenv("RAG_ANCHOR_PDF_OCR_SOCKET", raising=False)
    path = submit_pdf(client, headers, "native", make_pdf("Native text"))
    run_worker()
    preview = client.get(path, headers=headers).json()["data"]
    assert preview["status"] == "preview_ready"
    assert preview["pdf_ocr"] is None
    assert preview["has_searchable_pdf"] is False


def test_busy_ocr_retries_and_reports_a_stable_failure(
    ocr_http: tuple[Client, dict[str, str]],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, headers = ocr_http
    path = submit_pdf(client, headers, "busy", make_pdf(None, scanned=frozenset({1})))
    job_id = client.get(path, headers=headers).json()["data"]["job_id"]
    job = db_session.get(Job, job_id)
    assert job is not None
    job.max_attempts = 2
    db_session.commit()

    async def busy(_request: Request) -> Response:
        return Response(status_code=503)

    with serve_ocr(Starlette(routes=[Route("/ocr", busy, methods=["POST"])])) as socket:
        monkeypatch.setenv("RAG_ANCHOR_PDF_OCR_SOCKET", socket)
        run_worker()
        queued = client.get(path, headers=headers).json()["data"]
        assert queued["status"] == "queued"
        assert queued["processing_phase"] is None
        db_session.refresh(job)
        job.run_after = datetime.now(UTC)
        db_session.commit()
        run_worker()
    failed = client.get(path, headers=headers).json()["data"]
    assert failed["status"] == "failed"
    assert failed["failure_reason"] == "ocr_unavailable"
    assert client.get(f"{path}/searchable-pdf", headers=headers).status_code == 404


@pytest.mark.parametrize("discard", [True, False])
def test_temporary_ocr_pdf_is_cleared_on_discard_or_expiry(
    ocr_http: tuple[Client, dict[str, str]],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    discard: bool,
) -> None:
    client, headers = ocr_http
    path = submit_pdf(
        client, headers, "temporary", make_pdf(None, scanned=frozenset({1}))
    )

    async def recognize(_request: Request) -> Response:
        return Response(
            make_pdf("Recognized text"),
            media_type="application/pdf",
            headers={"X-OCR-Engine": ENGINE_VERSION},
        )

    with serve_ocr(
        Starlette(routes=[Route("/ocr", recognize, methods=["POST"])])
    ) as socket:
        monkeypatch.setenv("RAG_ANCHOR_PDF_OCR_SOCKET", socket)
        run_worker()
    preview = client.get(path, headers=headers).json()["data"]
    assert preview["has_searchable_pdf"] is True
    row = db_session.get(DocumentImport, preview["import_id"])
    assert row is not None
    if discard:
        assert client.post(f"{path}/cancel", headers=headers).status_code == 200
    else:
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db_session.commit()
        run_worker()
    assert client.get(f"{path}/searchable-pdf", headers=headers).status_code == 404
    db_session.refresh(row)
    assert row.searchable_pdf_bytes is None
    assert row.searchable_pdf_sha256 is None


def test_searchable_pdf_routes_document_binary_success_and_json_errors(
    ocr_http: tuple[Client, dict[str, str]],
) -> None:
    client, _ = ocr_http
    paths = client.get("/openapi.json").json()["paths"]
    for route in (
        f"{IMPORTS}/{{import_id}}/searchable-pdf",
        "/api/v1/admin/documents/{document_id}/searchable-pdf",
    ):
        operation = paths[route]["get"]
        assert operation["security"]
        assert operation["responses"]["200"]["content"] == {
            "application/pdf": {"schema": {"type": "string", "format": "binary"}}
        }
        for error in ("401", "404", "422", "503"):
            assert "application/json" in operation["responses"][error]["content"]


@pytest.mark.parametrize("retire", ["deactivate", "delete"])
def test_searchable_pdf_is_owned_then_bound_to_the_committed_revision(
    ocr_http: tuple[Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    retire: str,
) -> None:
    client, headers = ocr_http
    original = make_pdf(None, scanned=frozenset({1}))
    searchable = make_pdf("Recognized B-120")

    async def recognize(request: Request) -> Response:
        assert await request.body() == original
        return Response(
            searchable,
            media_type="application/pdf",
            headers={"X-OCR-Engine": ENGINE_VERSION},
        )

    path = submit_pdf(client, headers, "archive", original)
    with serve_ocr(
        Starlette(routes=[Route("/ocr", recognize, methods=["POST"])])
    ) as socket:
        monkeypatch.setenv("RAG_ANCHOR_PDF_OCR_SOCKET", socket)
        run_worker()
    download = f"{path}/searchable-pdf"
    preview = client.get(path, headers=headers).json()["data"]
    assert preview["status"] == "preview_ready"
    assert client.get(download).status_code == 401
    response = client.get(download, headers=headers)
    assert response.status_code == 200
    assert response.content == searchable
    assert response.headers["content-type"] == "application/pdf"
    assert (
        response.headers["content-disposition"]
        == 'attachment; filename="searchable.pdf"'
    )
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"

    db_session.add(
        Admin(
            id="other-ocr",
            username="other-ocr",
            password_hash=hash_password("local-other-ocr"),
        )
    )
    db_session.commit()
    second = client.post(
        "/api/v1/auth/login",
        json={"username": "other-ocr", "password": "local-other-ocr"},
    )
    other_headers = {"Authorization": f"Bearer {second.json()['data']['token']}"}
    assert client.get(download, headers=other_headers).status_code == 404

    confirmation = {"preview_fingerprint": preview["preview_fingerprint"]}
    row = db_session.get(DocumentImport, preview["import_id"])
    assert row is not None
    row.searchable_pdf_bytes = make_pdf("Wrong text")
    db_session.commit()
    stale = client.post(f"{path}/commit", headers=headers, json=confirmation)
    assert stale.status_code == 409
    assert stale.json()["data"]["reason"] == "preview_stale"
    row.searchable_pdf_bytes = searchable
    db_session.commit()
    committed = client.post(f"{path}/commit", headers=headers, json=confirmation)
    assert committed.status_code == 200, committed.json()
    receipt = committed.json()["data"]
    assert (
        client.post(f"{path}/commit", headers=headers, json=confirmation).json()["data"]
        == receipt
    )
    assert client.get(download, headers=headers).status_code == 404

    doc_path = f"/api/v1/admin/documents/{receipt['document_id']}"
    revision_id = receipt["revision_id"]
    args = {"revision_id": revision_id}
    version_download = f"{doc_path}/searchable-pdf"
    assert (
        client.get(version_download, params=args, headers=headers).content == searchable
    )
    assert (
        client.get(
            version_download, params={"revision_id": "other"}, headers=headers
        ).status_code
        == 404
    )
    detail = client.get(doc_path, headers=headers).json()["data"]
    assert detail["revisions"][0]["has_searchable_pdf"] is True
    stored = db_session.get(DocumentRevisionInput, revision_id)
    assert stored is not None
    assert stored.content_bytes == original
    assert stored.searchable_pdf_sha256 == hashlib.sha256(searchable).hexdigest()

    monkeypatch.setenv("RAG_ANCHOR_PDF_OCR_ENABLED", "0")
    disabled = cast(
        Client,
        TestClient(
            create_app(settings=get_settings(), session_factory=session_factory)
        ),
    )
    assert (
        disabled.get(version_download, params=args, headers=headers).content
        == searchable
    )
    retirement = (
        client.post(f"{doc_path}/deactivate", headers=headers)
        if retire == "deactivate"
        else client.delete(doc_path, headers=headers)
    )
    assert retirement.status_code == 200
    assert client.get(version_download, params=args, headers=headers).status_code == 404
    assert (
        client.get(doc_path, headers=headers).json()["data"]["revisions"][0][
            "has_searchable_pdf"
        ]
        is False
    )


def test_searchable_pdf_download_is_available_while_replacement_awaits_publication(
    ocr_http: tuple[Client, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, headers = ocr_http
    first_path = submit_pdf(client, headers, "archive", make_pdf("Original archive"))
    run_worker()

    def confirm(path: str) -> dict[str, str]:
        preview = client.get(path, headers=headers).json()["data"]
        assert preview["status"] == "preview_ready"
        response = client.post(
            path + "/commit",
            headers=headers,
            json={"preview_fingerprint": preview["preview_fingerprint"]},
        )
        assert response.status_code == 200, response.text
        return cast(dict[str, str], response.json()["data"])

    first = confirm(first_path)
    library = "/api/v1/admin/knowledge-bases/default"
    index = client.post(library + "/reindex", headers=headers)
    assert index.status_code == 202, index.text
    run_worker()
    scanned = make_pdf(None, scanned=frozenset({1}))
    searchable = make_pdf("Recognized replacement rules")

    async def recognize(request: Request) -> Response:
        assert await request.body() == scanned
        return Response(
            searchable,
            media_type="application/pdf",
            headers={"X-OCR-Engine": ENGINE_VERSION},
        )

    accepted = client.post(
        library + f"/documents/{first['document_id']}/replacement-imports",
        headers=headers,
        data={
            "request_key": "scanned-replacement",
            "expected_active_revision_id": first["revision_id"],
        },
        files={"file": ("archive.pdf", scanned)},
    )
    assert accepted.status_code == 202, accepted.text
    path = f"{IMPORTS}/{accepted.json()['data']['import_id']}"
    with serve_ocr(
        Starlette(routes=[Route("/ocr", recognize, methods=["POST"])])
    ) as socket:
        monkeypatch.setenv("RAG_ANCHOR_PDF_OCR_SOCKET", socket)
        run_worker()
    assert client.get(path + "/searchable-pdf", headers=headers).content == searchable
    staged = confirm(path)
    document_path = f"/api/v1/admin/documents/{first['document_id']}"
    detail = client.get(document_path, headers=headers).json()["data"]
    assert detail["document"]["ready_revision_id"] == staged["revision_id"]
    query = {"revision_id": staged["revision_id"]}
    download = document_path + "/searchable-pdf"
    assert client.get(download, params=query).status_code == 401
    saved = client.get(download, params=query, headers=headers)
    assert saved.status_code == 200, saved.text
    assert saved.content == searchable
    versions = {rev["id"]: rev for rev in detail["revisions"]}
    assert versions[staged["revision_id"]]["has_searchable_pdf"] is True

    published = client.post(
        document_path + "/publish-index", headers=headers, json=query
    )
    assert published.status_code == 202, published.text
    run_worker()
    assert client.get(download, params=query, headers=headers).content == searchable
    assert (
        client.post(document_path + "/deactivate", headers=headers).status_code == 200
    )
    assert client.get(download, params=query, headers=headers).status_code == 404
