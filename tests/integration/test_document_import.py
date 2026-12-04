"""Upload imports through the admin API and an independent database worker."""

from __future__ import annotations

import subprocess
import sys
from io import BytesIO
from pathlib import Path
from typing import Any, cast
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from httpx import Client
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import create_app
from rag_anchor.config import get_settings

IMPORTS = "/api/v1/admin/document-imports"


def make_docx() -> bytes:
    buffer = BytesIO()
    long_text = " ".join(["保留数值 -12.50% 与编号 A-01。"] * 84)
    with ZipFile(buffer, "w") as package:
        package.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.'
            'wordprocessingml.document.main+xml"/></Types>',
        )
        package.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/></Relationships>',
        )
        package.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:body><w:p><w:pPr><w:outlineLvl w:val="0"/></w:pPr>'
            "<w:r><w:t>验收章节</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>表格前</w:t></w:r></w:p>"
            '<w:tbl><w:tblPr/><w:tblGrid><w:gridCol w:w="1200"/></w:tblGrid>'
            "<w:tr><w:tc><w:p><w:r><w:t>A-01</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
            '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/>'
            "</w:numPr></w:pPr><w:r><w:t>表格后条目</w:t></w:r></w:p>"
            f"<w:p><w:r><w:t>{long_text}</w:t></w:r></w:p></w:body></w:document>",
        )
    return buffer.getvalue()


@pytest.fixture
def imports_http(
    db_session: Session,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Client, dict[str, str]]:
    del db_session
    monkeypatch.setenv("RAG_ANCHOR_DOCUMENT_IMPORTS_ENABLED", "1")
    client = cast(
        Client,
        TestClient(
            create_app(settings=get_settings(), session_factory=session_factory)
        ),
    )
    login = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "import-test", "password": "local-admin-pass-1"},
    )
    assert login.status_code == 200
    return client, {"Authorization": f"Bearer {login.json()['data']['token']}"}


def run_worker() -> None:
    subprocess.run(
        [sys.executable, "-m", "rag_anchor.jobs.worker", "--once"],
        check=True,
        timeout=25,
        capture_output=True,
    )


@pytest.mark.integration
def test_docx_preview_requires_worker_and_preserves_source(
    imports_http: tuple[Client, dict[str, str]],
) -> None:
    client, headers = imports_http
    response = client.post(
        f"{IMPORTS}/file",
        headers=headers,
        data={"knowledge_base_id": "default", "request_key": "docx-worker"},
        files={"file": ("sample.docx", make_docx(), "application/octet-stream")},
    )
    assert response.status_code == 202, response.json()
    root = f"{IMPORTS}/{response.json()['data']['import_id']}"
    assert client.get(root, headers=headers).json()["data"]["status"] == "queued"

    run_worker()

    result = client.get(root, headers=headers)
    assert result.status_code == 200
    assert result.json()["data"]["status"] == "preview_ready", result.json()
    chunks: list[dict[str, Any]] = client.get(f"{root}/chunks", headers=headers).json()[
        "data"
    ]["items"]
    assert [item["content"] for item in chunks[:4]] == [
        "验收章节",
        "表格前",
        "A-01",
        "表格后条目",
    ]
    assert chunks[2]["source_location"] == {
        "kind": "docx",
        "section_kind": "table",
        "ordinal": 3,
        "row_start": 1,
        "row_end": 1,
    }
    assert len(chunks[4:]) > 1
    for chunk in chunks[4:]:
        assert "-12.50%" in chunk["content"] and "A-01" in chunk["content"]
        assert chunk["source_location"]["ordinal"] == 5


def test_reject_bad_signatures_report_bad_packages_and_keep_text_upload(
    imports_http: tuple[Client, dict[str, str]],
) -> None:
    client, headers = imports_http
    fields = {"knowledge_base_id": "default", "request_key": "invalid-docx"}
    invalid = client.post(
        f"{IMPORTS}/file",
        headers=headers,
        data=fields,
        files={"file": ("renamed.docx", b"not a DOCX")},
    )
    assert invalid.status_code == 422

    queued = client.post(
        f"{IMPORTS}/file",
        headers=headers,
        data=fields,
        files={"file": ("corrupt.docx", b"PK\x03\x04bad package")},
    )
    assert queued.status_code == 202
    run_worker()
    import_id = queued.json()["data"]["import_id"]
    status = client.get(f"{IMPORTS}/{import_id}", headers=headers).json()["data"]
    assert status["status"] == "failed"
    assert status["failure_reason"] == "invalid_document"

    for extension in ("md", "txt"):
        text = client.post(
            "/api/v1/admin/document-previews",
            headers=headers,
            data={"knowledge_base_id": "default"},
            files={"file": (f"plain.{extension}", b"Original text upload")},
        )
        assert text.status_code == 200
        assert text.json()["data"]["chunk_count"] == 1


def test_import_availability_is_enforced_by_the_api(
    imports_http: tuple[Client, dict[str, str]],
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, headers = imports_http
    endpoint = f"{IMPORTS}/capabilities?knowledge_base_id=default"
    assert client.get(endpoint).status_code == 401
    formats = client.get(endpoint, headers=headers).json()["data"]["file_formats"]
    assert "docx" in formats
    monkeypatch.setenv("RAG_ANCHOR_DOCUMENT_IMPORTS_ENABLED", "0")
    with TestClient(
        create_app(settings=get_settings(), session_factory=session_factory)
    ) as test_client:
        disabled = cast(Client, test_client)
        assert (
            disabled.get(endpoint, headers=headers).json()["data"]["file_formats"] == []
        )
        rejected = disabled.post(
            f"{IMPORTS}/file",
            headers=headers,
            data={"knowledge_base_id": "default", "request_key": "blocked"},
            files={"file": ("sample.docx", make_docx())},
        )
        assert rejected.status_code == 503
        assert rejected.json()["data"]["reason"] == "import_disabled"


def test_other_admin_cannot_open_or_cancel_import(
    imports_http: tuple[Client, dict[str, str]], db_session: Session
) -> None:
    from rag_anchor.auth.passwords import hash_password
    from rag_anchor.db.models import Admin

    client, headers = imports_http
    accepted = client.post(
        f"{IMPORTS}/file",
        headers=headers,
        data={"knowledge_base_id": "default", "request_key": "owned"},
        files={"file": ("sample.docx", make_docx())},
    )
    assert accepted.status_code == 202
    ids = accepted.json()["data"]
    username = "second-import-admin"
    password = "local-admin-pass-2"
    db_session.add(
        Admin(
            id="second-admin", username=username, password_hash=hash_password(password)
        )
    )
    db_session.commit()
    login = client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    assert login.status_code == 200
    other = {"Authorization": f"Bearer {login.json()['data']['token']}"}
    root = f"{IMPORTS}/{ids['import_id']}"
    assert client.get(root, headers=other).status_code == 404
    assert client.get(f"{root}/chunks", headers=other).status_code == 404
    cancel = client.post(f"/api/v1/admin/jobs/{ids['job_id']}/cancel", headers=other)
    assert cancel.status_code == 404
    assert client.get(root, headers=headers).json()["data"]["status"] == "queued"


def test_import_routes_describe_auth_and_error_schema(
    imports_http: tuple[Client, dict[str, str]],
) -> None:
    client, _ = imports_http
    paths = client.get("/openapi.json").json()["paths"]
    file_route = paths[f"{IMPORTS}/file"]["post"]
    assert file_route["security"] == [{"Bearer": []}]
    assert "multipart/form-data" in file_route["requestBody"]["content"]
    assert set(file_route["responses"]) >= {"202", "401", "409", "413", "422", "503"}
    chunks_route = paths[f"{IMPORTS}/{{import_id}}/chunks"]["get"]
    assert chunks_route["security"] == [{"Bearer": []}]
    assert "409" in chunks_route["responses"]


def test_confirm_once_publish_and_recall_exact_docx_chunk(
    imports_http: tuple[Client, dict[str, str]], db_session: Session
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from rag_anchor.db.models import DocumentRevisionInput

    client, headers = imports_http
    fields = {"knowledge_base_id": "default", "request_key": "one-import"}
    upload = {"file": ("sample.docx", make_docx())}
    accepted = client.post(
        f"{IMPORTS}/file",
        headers=headers,
        data=fields,
        files=upload,
    )
    assert accepted.status_code == 202
    repeated = client.post(
        f"{IMPORTS}/file",
        headers=headers,
        data=fields,
        files=upload,
    )
    assert repeated.json()["data"] == accepted.json()["data"]
    changed = client.post(
        f"{IMPORTS}/file",
        headers=headers,
        data={**fields, "title": "another title"},
        files=upload,
    )
    assert changed.status_code == 409
    assert changed.json()["data"]["reason"] == "request_key_conflict"
    root = f"{IMPORTS}/{accepted.json()['data']['import_id']}"
    run_worker()
    preview = client.get(root, headers=headers).json()["data"]
    query = {
        "knowledge_base_id": "default",
        "question": "表格后条目",
        "top_k": 5,
    }
    retrieve = "/api/v1/admin/retrieval/inspect"
    assert client.post(retrieve, headers=headers, json=query).status_code == 409
    rejected = client.post(
        f"{root}/commit",
        headers=headers,
        json={"preview_fingerprint": "x" * 64},
    )
    assert rejected.status_code == 409
    assert rejected.json()["data"]["reason"] == "preview_stale"
    confirmation = {"preview_fingerprint": preview["preview_fingerprint"]}
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            client.post, f"{root}/commit", headers=headers, json=confirmation
        )
        second = pool.submit(
            client.post, f"{root}/commit", headers=headers, json=confirmation
        )
    first_response, second_response = first.result(), second.result()
    assert first_response.status_code == 200, first_response.json()
    assert second_response.status_code == 200, second_response.json()
    receipt = first_response.json()["data"]
    assert second_response.json()["data"] == receipt
    original = db_session.get(DocumentRevisionInput, receipt["revision_id"])
    assert original is not None
    assert original.content_bytes == upload["file"][1]
    assert original.parser_version.startswith("python-docx/")

    assert client.get(root, headers=headers).json()["data"]["receipt"] == receipt
    chunks = client.get(
        f"/api/v1/admin/revisions/{receipt['revision_id']}/chunks",
        headers=headers,
    ).json()["data"]["items"]
    assert len(chunks) == preview["chunk_count"]
    assert chunks[3]["content"] == "表格后条目"
    assert chunks[3]["metadata"]["source_location"]["ordinal"] == 4
    assert "-12.50%" in chunks[4]["content"]
    assert client.post(retrieve, headers=headers, json=query).status_code == 409

    queued = client.post(
        "/api/v1/admin/knowledge-bases/default/reindex", headers=headers
    )
    assert queued.status_code == 202, queued.json()
    run_worker()
    retrieved = client.post(retrieve, headers=headers, json=query)
    assert retrieved.status_code == 200, retrieved.json()
    evidence = retrieved.json()["data"]["items"]
    assert any(item["chunk_id"] == chunks[3]["id"] for item in evidence)


def test_cancel_owned_preview_prevents_later_confirmation(
    imports_http: tuple[Client, dict[str, str]],
) -> None:
    client, headers = imports_http
    accepted = client.post(
        f"{IMPORTS}/file",
        headers=headers,
        data={"knowledge_base_id": "default", "request_key": "discard"},
        files={"file": ("sample.docx", make_docx())},
    )
    assert accepted.status_code == 202
    root = f"{IMPORTS}/{accepted.json()['data']['import_id']}"
    run_worker()
    status = client.get(root, headers=headers).json()["data"]
    assert status["status"] == "preview_ready"

    discarded = client.post(f"{root}/cancel", headers=headers)
    assert discarded.status_code == 200
    assert discarded.json()["data"]["status"] == "cancelled"
    assert client.get(root, headers=headers).json()["data"]["status"] == "cancelled"
    confirmation = client.post(
        f"{root}/commit",
        headers=headers,
        json={"preview_fingerprint": status["preview_fingerprint"]},
    )
    assert confirmation.status_code == 409
    assert confirmation.json()["data"]["reason"] == "import_not_ready"


def test_old_attempt_cannot_mutate_a_reclaimed_import_job(
    imports_http: tuple[Client, dict[str, str]], db_session: Session
) -> None:
    from datetime import UTC, datetime, timedelta

    from rag_anchor.db.models import Job
    from rag_anchor.jobs.queue import (
        claim_next_job,
        heartbeat_job,
        reclaim_expired_leases,
    )
    from rag_anchor.jobs.runner import finalize_job_failure, finalize_job_success

    client, headers = imports_http
    accepted = client.post(
        f"{IMPORTS}/file",
        headers=headers,
        data={"knowledge_base_id": "default", "request_key": "reclaimed"},
        files={"file": ("sample.docx", make_docx())},
    )
    assert accepted.status_code == 202
    job_id: str = accepted.json()["data"]["job_id"]
    start = datetime.now(UTC)
    worker_id = "reused-worker"
    first = claim_next_job(db_session, worker_id=worker_id, lease_seconds=5, now=start)
    assert first is not None and first.id == job_id
    old_attempt = first.attempt
    db_session.commit()

    assert reclaim_expired_leases(db_session, now=start + timedelta(seconds=6)) == 1
    db_session.commit()
    later = start + timedelta(seconds=8)
    current = claim_next_job(
        db_session, worker_id=worker_id, lease_seconds=5, now=later
    )
    assert current is not None and current.attempt > old_attempt
    lease = current.lease_expires_at
    db_session.commit()
    assert not heartbeat_job(
        db_session,
        job_id=job_id,
        worker_id=worker_id,
        lease_seconds=60,
        expected_attempt=old_attempt,
        now=later,
    )
    row = db_session.get(Job, job_id)
    assert row is not None
    assert not finalize_job_success(
        db_session,
        row,
        worker_id=worker_id,
        expected_attempt=old_attempt,
        now=later,
    )
    assert not finalize_job_failure(
        db_session,
        row,
        RuntimeError("old attempt failure"),
        worker_id=worker_id,
        expected_attempt=old_attempt,
        now=later,
    )
    assert row.status == "running" and row.lease_expires_at == lease


def test_expired_import_clears_the_draft_and_retains_expired_status(
    imports_http: tuple[Client, dict[str, str]], db_session: Session
) -> None:
    from datetime import UTC, datetime, timedelta

    from rag_anchor.db.models import DocumentImport

    client, headers = imports_http
    accepted = client.post(
        f"{IMPORTS}/file",
        headers=headers,
        data={"knowledge_base_id": "default", "request_key": "expiry"},
        files={"file": ("sample.docx", make_docx())},
    )
    assert accepted.status_code == 202
    import_id: str = accepted.json()["data"]["import_id"]
    row = db_session.get(DocumentImport, import_id)
    assert row is not None
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db_session.commit()

    run_worker()
    db_session.refresh(row)
    assert row.content_bytes is None and row.preview_json is None
    root = f"{IMPORTS}/{import_id}"
    assert client.get(root, headers=headers).json()["data"]["status"] == "expired"
    chunks = client.get(f"{root}/chunks", headers=headers)
    assert chunks.status_code == 409
    assert chunks.json()["data"]["reason"] == "import_expired"


def test_expiry_moves_past_a_full_batch_of_cleared_previews(
    imports_http: tuple[Client, dict[str, str]], db_session: Session
) -> None:
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import insert, update
    from sqlalchemy.dialects.postgresql import JSONB

    from rag_anchor.db.models import DocumentImport, Job
    from rag_anchor.uploads.imports import DocumentImportService

    client, headers = imports_http
    accepted = client.post(
        f"{IMPORTS}/file",
        headers=headers,
        data={"knowledge_base_id": "default", "request_key": "expiry-batch"},
        files={"file": ("sample.docx", make_docx())},
    )
    assert accepted.status_code == 202
    row = db_session.get(DocumentImport, accepted.json()["data"]["import_id"])
    assert row is not None
    now = datetime.now(UTC)
    row.expires_at = now - timedelta(seconds=1)
    db_session.execute(
        insert(Job),
        [
            {
                "id": f"expired-job-{i}",
                "kind": "parse_document_import",
                "knowledge_base_id": row.knowledge_base_id,
                "status": "succeeded",
            }
            for i in range(101)
        ],
    )
    db_session.execute(
        insert(DocumentImport),
        [
            {
                "id": f"expired-import-{i}",
                "job_id": f"expired-job-{i}",
                "admin_id": row.admin_id,
                "knowledge_base_id": row.knowledge_base_id,
                "request_key": f"expiry-batch-{i}",
                "request_fingerprint": row.request_fingerprint,
                "file_format": row.file_format,
                "filename": row.filename,
                "title": row.title,
                "size_bytes": row.size_bytes,
                "chunk_config_json": row.chunk_config_json,
                "preview_json": {"chunks": []},
                "expires_at": now - timedelta(minutes=1),
            }
            for i in range(101)
        ],
    )
    db_session.execute(
        update(DocumentImport)
        .where(DocumentImport.id == "expired-import-0")
        .values(preview_json=JSONB.NULL, expires_at=now - timedelta(minutes=2))
    )
    db_session.commit()

    service = DocumentImportService(db_session, get_settings())
    assert service.delete_expired(now=now) == 100
    assert service.delete_expired(now=now) == 1
    assert service.delete_expired(now=now) == 0
    db_session.refresh(row)
    assert row.content_bytes is None


def make_pdf(*pages: str | None, scanned: frozenset[int] = frozenset()) -> bytes:
    """An independent, text-layer PDF fixture with physical page order."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    kids: list[str] = []
    for number, text in enumerate(pages, 1):
        page_id = len(objects) + 1
        stream_id = page_id + 1
        kids.append(f"{page_id} 0 R")
        page = (
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            "/Resources << /Font << /F1 3 0 R >> >> "
            f"/Contents {stream_id} 0 R >>"
        )
        objects.append(page.encode())
        stream = f"BT /F1 12 Tf 20 730 Td ({text}) Tj ET".encode() if text else b""
        if number in scanned:
            stream += b"\nq BI /W 1 /H 1 /BPC 8 /CS /G ID \x00 EI Q"

        objects.append(
            f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream"
        )
    objects[1] = (
        f"<< /Type /Pages /Count {len(pages)} /Kids [{' '.join(kids)}] >>".encode()
    )
    content = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(content))
        content.extend(f"{i} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(content)
    content.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        content.extend(f"{offset:010d} 00000 n \n".encode())
    trailer = (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    )
    content.extend(trailer.encode())
    return bytes(content)


def preview_file(
    client: Client,
    headers: dict[str, str],
    name: str,
    content: bytes,
) -> tuple[str, dict[str, Any]]:
    response = client.post(
        f"{IMPORTS}/file",
        headers=headers,
        data={"knowledge_base_id": "default", "request_key": name.split(".")[0]},
        files={"file": (name, content)},
    )
    assert response.status_code == 202, response.json()
    root = f"{IMPORTS}/{response.json()['data']['import_id']}"
    run_worker()
    return root, cast(dict[str, Any], client.get(root, headers=headers).json()["data"])


@pytest.mark.parametrize(
    ("page_text", "page_start"),
    [(" ".join(["padded"] * 520), 2), ("Short first page", 1)],
    ids=["separate-pages", "combined-pages"],
)
def test_pdf_page_location_survives_import_and_retrieval(
    imports_http: tuple[Client, dict[str, str]],
    page_text: str,
    page_start: int,
) -> None:
    client, headers = imports_http
    root, status = preview_file(
        client,
        headers,
        "report.pdf",
        make_pdf(page_text, "PDF_ANCHOR retains -12.50%."),
    )
    assert status["status"] == "preview_ready", status
    preview: list[dict[str, Any]] = client.get(
        f"{root}/chunks", headers=headers
    ).json()["data"]["items"]
    expected_location = {"kind": "pdf", "page_start": page_start, "page_end": 2}
    expected = next(chunk for chunk in preview if "PDF_ANCHOR" in chunk["content"])
    assert expected["source_location"] == expected_location
    assert "-12.50%" in expected["content"]
    committed = client.post(
        f"{root}/commit",
        headers=headers,
        json={"preview_fingerprint": status["preview_fingerprint"]},
    )
    assert committed.status_code == 200, committed.json()
    revision_id = committed.json()["data"]["revision_id"]
    rebuild = client.post(
        "/api/v1/admin/knowledge-bases/default/reindex", headers=headers
    )
    assert rebuild.status_code == 202
    run_worker()
    retrieved = client.post(
        "/api/v1/admin/retrieval/inspect",
        headers=headers,
        json={"knowledge_base_id": "default", "question": "PDF_ANCHOR"},
    )
    assert retrieved.status_code == 200, retrieved.json()
    evidence: list[dict[str, Any]] = retrieved.json()["data"]["items"]
    hit = next(item for item in evidence if "PDF_ANCHOR" in item["snippet"])
    assert hit["revision_id"] == revision_id
    stored = client.get(
        f"/api/v1/admin/revisions/{revision_id}/chunks",
        headers=headers,
    ).json()["data"]["items"]
    assert stored[expected["position"]]["id"] == hit["chunk_id"]
    assert (
        stored[expected["position"]]["metadata"]["source_location"] == expected_location
    )


def test_pdf_reports_unreadable_pages_without_merging_across_them(
    imports_http: tuple[Client, dict[str, str]],
) -> None:
    client, headers = imports_http
    root, status = preview_file(
        client,
        headers,
        "mixed.pdf",
        make_pdf("First", None, "Third", scanned=frozenset({2})),
    )
    assert status["status"] == "preview_ready", status
    assert status["warnings"] == ["第 2 页未提取到文字，可能需要 OCR。"]
    preview: list[dict[str, Any]] = client.get(
        f"{root}/chunks", headers=headers
    ).json()["data"]["items"]
    assert [item["source_location"]["page_start"] for item in preview] == [1, 3]


def test_pdf_rejects_scans_encryption_and_over_budget_documents(
    imports_http: tuple[Client, dict[str, str]],
) -> None:
    from pypdf import PdfWriter

    client, headers = imports_http
    encrypted = BytesIO()
    writer = PdfWriter(clone_from=BytesIO(make_pdf("Private example")))
    writer.encrypt("example")
    writer.write(encrypted)
    for filename, data, reason in (
        ("scan.pdf", make_pdf(None, scanned=frozenset({1})), "ocr_required"),
        ("blank.pdf", make_pdf(None), "empty_document"),
        ("encrypted.pdf", encrypted.getvalue(), "encrypted_document"),
        ("broken.pdf", b"%PDF-1.4 corrupted", "invalid_document"),
        ("too-many.pdf", make_pdf(*([None] * 201)), "parse_limit"),
    ):
        _, result = preview_file(client, headers, filename, data)
        assert (result["status"], result["failure_reason"]) == ("failed", reason), (
            filename
        )


def make_xlsx() -> bytes:
    from datetime import date

    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "预算"
    sheet.append(("编号", "比例", "金额", "计算结果"))
    sheet.append(("XLSX_ANCHOR A-01", -0.125, -328, "=SUM(200,300)"))
    sheet["B2"].number_format = "0.00%"
    number_format = '"$"0.00"; positive";-"¥"#,##0.00;"€"0.00'
    sheet["C2"].number_format = number_format
    sheet["A3"], sheet["C3"] = "正数", 12.5
    sheet["A5"], sheet["C5"] = "零值", 0
    sheet["C3"].number_format = sheet["C5"].number_format = number_format
    sheet["A4"] = "实际第 4 行"
    sheet["D4"] = "=4+5"
    other = book.create_sheet("日期")
    other.append(("标记", "日期"))
    other.append(("DATE_SAMPLE", date(2026, 1, 20)))
    hidden = book.create_sheet("隐藏")
    hidden.sheet_state = "hidden"
    hidden["A1"] = "HIDDEN_SENTINEL"

    raw = BytesIO()
    book.save(raw)
    rewritten = BytesIO()
    with ZipFile(raw) as original, ZipFile(rewritten, "w") as target:
        for member in original.namelist():
            payload = original.read(member)
            if member == "xl/worksheets/sheet1.xml":
                before = b"<f>4+5</f><v></v>"
                assert before in payload
                payload = payload.replace(before, b"<f>4+5</f><v>123</v>", 1)
            target.writestr(member, payload)
    book.close()
    return rewritten.getvalue()


def test_xlsx_preserves_visible_cells_cached_values_and_recall_location(
    imports_http: tuple[Client, dict[str, str]],
) -> None:
    client, headers = imports_http
    root, status = preview_file(client, headers, "budget.xlsx", make_xlsx())
    assert status["status"] == "preview_ready", status
    assert any("预算!D2" in warning for warning in status["warnings"])
    preview: list[dict[str, Any]] = client.get(
        f"{root}/chunks",
        headers=headers,
    ).json()["data"]["items"]
    rows = [item["content"] for item in preview]
    assert not any(
        "HIDDEN_SENTINEL" in value or "SUM(200,300)" in value for value in rows
    )
    assert any("DATE_SAMPLE" in value and "2026-01-20" in value for value in rows)
    assert any("实际第 4 行" in value and "123" in value for value in rows)
    assert any("正数" in value and "$12.50" in value for value in rows)
    assert any("零值" in value and "€0.00" in value for value in rows)
    row = next(item for item in preview if "XLSX_ANCHOR" in item["content"])
    assert all(part in row["content"] for part in ("A-01", "-12.50%", "-¥328.00"))
    assert row["source_location"] == {
        "kind": "xlsx",
        "sheet": "预算",
        "range": "A2:C2",
        "header_range": "A1:D1",
    }

    committed = client.post(
        f"{root}/commit",
        headers=headers,
        json={"preview_fingerprint": status["preview_fingerprint"]},
    )
    assert committed.status_code == 200, committed.json()
    revision_id = committed.json()["data"]["revision_id"]
    queued = client.post(
        "/api/v1/admin/knowledge-bases/default/reindex", headers=headers
    )
    assert queued.status_code == 202
    run_worker()
    retrieved = client.post(
        "/api/v1/admin/retrieval/inspect",
        headers=headers,
        json={"knowledge_base_id": "default", "question": "XLSX_ANCHOR"},
    )
    assert retrieved.status_code == 200, retrieved.json()
    evidence: list[dict[str, Any]] = retrieved.json()["data"]["items"]
    hit = next(item for item in evidence if "XLSX_ANCHOR" in item["snippet"])
    assert hit["revision_id"] == revision_id
    stored = client.get(
        f"/api/v1/admin/revisions/{revision_id}/chunks",
        headers=headers,
    ).json()["data"]["items"]
    assert stored[row["position"]]["id"] == hit["chunk_id"]
    assert (
        stored[row["position"]]["metadata"]["source_location"] == row["source_location"]
    )


def test_xlsx_bounds_visible_sheets_and_sparse_rows(
    imports_http: tuple[Client, dict[str, str]],
) -> None:
    from openpyxl import Workbook

    client, headers = imports_http
    books: list[tuple[str, bytes]] = []
    book = Workbook()
    for number in range(50):
        book.create_sheet(f"Visible-{number}")
    many = BytesIO()
    book.save(many)
    book.close()
    books.append(("many-sheets.xlsx", many.getvalue()))

    book = Workbook()
    sheet = book.active
    assert sheet is not None
    for number in range(1, 102):
        sheet.cell(number, 1000, "Sparse budget row")
    wide = BytesIO()
    book.save(wide)
    book.close()
    books.append(("wide.xlsx", wide.getvalue()))
    for filename, data in books:
        root, status = preview_file(client, headers, filename, data)
        assert (
            status["status"] == "failed" and status["failure_reason"] == "parse_limit"
        )
        assert client.get(f"{root}/chunks", headers=headers).status_code == 409


@pytest.mark.integration
@pytest.mark.parametrize("extension", ["docx", "pdf", "xlsx"])
def test_binary_import_reports_unsupported_reparse_format(
    extension: str, imports_http: tuple[Client, dict[str, str]]
) -> None:
    client, headers = imports_http
    file = Path("frontend/e2e/fixtures-data") / f"import-sample.{extension}"
    accepted = client.post(
        f"{IMPORTS}/file",
        headers=headers,
        data={"knowledge_base_id": "default", "request_key": "reparse-" + extension},
        files={"file": (file.name, file.read_bytes(), "application/octet-stream")},
    )
    assert accepted.status_code == 202, accepted.json()
    root = f"{IMPORTS}/{accepted.json()['data']['import_id']}"
    run_worker()
    preview = client.get(root, headers=headers).json()["data"]
    receipt = client.post(
        root + "/commit",
        headers=headers,
        json={"preview_fingerprint": preview["preview_fingerprint"]},
    )
    assert receipt.status_code == 200, receipt.json()
    revision = receipt.json()["data"]
    enqueued = client.post(
        "/api/v1/admin/knowledge-bases/default/reindex", headers=headers
    )
    assert enqueued.status_code == 202, enqueued.json()
    run_worker()
    detail = client.get(
        f"/api/v1/admin/documents/{revision['document_id']}", headers=headers
    )
    assert detail.status_code == 200, detail.json()
    data = detail.json()["data"]
    assert data["document"]["active_revision_id"] == revision["revision_id"]
    assert data["reparse_status"] == "unsupported_format"
