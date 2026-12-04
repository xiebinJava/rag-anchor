"""Exercise dataset imports through the authenticated evaluation API."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from typing import cast
from zipfile import ZIP_DEFLATED, ZipFile

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy.orm import Session

from rag_anchor.app import create_app
from rag_anchor.config import Settings
from rag_anchor.db.models import (
    Chunk,
    Document,
    DocumentRevision,
    DocumentSourceContent,
    KnowledgeBase,
)
from rag_anchor.embeddings.indexing import DefaultIndexingService

DATASETS = "/api/v1/admin/evaluation/datasets"
HEADERS = "题号,问题,参考答案,预期文档,原文依据,是否应无答案"
NO_ANSWER = "Q02,测试服务的周末值班电话是什么？,,,,是"


def _client(db_session: Session, settings: Settings) -> httpx.Client:
    # Use the test fixture to reset the database before opening the admin app.
    db_session.commit()
    return cast(httpx.Client, TestClient(create_app(settings=settings)))


def _auth(client: httpx.Client) -> dict[str, str]:
    response = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "evaluation_admin", "password": "evaluation-fixture-only"},
    )
    assert response.status_code == 200
    return {"Authorization": "Bearer " + cast(str, response.json()["data"]["token"])}


def test_preview_evaluation_dataset_requires_auth_and_validates_rows(
    db_session: Session, migrated_database: Settings
) -> None:
    client = _client(db_session, migrated_database)
    request = {
        "source_knowledge_base_id": "default",
    }
    files = {"file": ("cases.csv", f"{HEADERS}\n{NO_ANSWER}\n".encode(), "text/csv")}

    assert (
        client.post(f"{DATASETS}/validate", data=request, files=files).status_code
        == 401
    )
    response = client.post(
        f"{DATASETS}/validate", data=request, files=files, headers=_auth(client)
    )

    assert response.status_code == 200, response.json()
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json()["data"]["case_count"] == 1
    assert response.json()["data"]["cases"] == [
        {
            "case_id": "Q02",
            "additional_evidence": [],
            "equivalent_anchors": [],
            "source_row": 2,
            "status": "available",
            "user_input": "测试服务的周末值班电话是什么？",
            "reference": None,
            "expected_document": None,
            "evidence_anchor": None,
            "expected_no_answer": True,
        }
    ]


ANSWER = "Q01,测试报告保留多久？,14 天,测试服务手册,报告保留 14 天,否"


def _publish_manual(
    session: Session, settings: Settings, doc_id: str = "evaluation-manual"
) -> None:
    doc = Document(
        id=doc_id,
        knowledge_base_id="default",
        title="测试服务手册",
        source_type="upload",
        external_id=f"{doc_id}-source",
    )
    session.add(doc)
    session.flush()
    revision = DocumentRevision(
        id=f"{doc_id}-v1",
        document_id=doc.id,
        content_hash="synthetic-evaluation-manual",
        chunk_config_hash=settings.chunk_config().stable_hash(),
        status="ready",
    )
    session.add(revision)
    session.flush()
    session.add_all(
        [
            Chunk(
                id=f"{doc_id}-p0",
                revision_id=revision.id,
                position=0,
                text="测试报告保留 14 天。",
                token_count=8,
            ),
            DocumentSourceContent(
                document_id=doc.id,
                content="测试报告保留\n14 天。",
                content_hash=revision.content_hash,
            ),
        ]
    )
    session.commit()
    DefaultIndexingService.create(session, settings=settings).build_index("default")
    session.commit()


def _csv(*rows: str) -> dict[str, tuple[str, bytes, str]]:
    return {
        "file": ("cases.csv", ("\n".join((HEADERS, *rows)) + "\n").encode(), "text/csv")
    }


def _xlsx(*rows: str) -> dict[str, tuple[str, bytes, str]]:
    output = BytesIO()
    workbook = Workbook()
    try:
        sheet = workbook.active
        assert sheet is not None
        for row in (HEADERS, *rows):
            sheet.append(row.split(","))
        workbook.save(output)
    finally:
        workbook.close()
    return {
        "file": (
            "cases.xlsx",
            output.getvalue(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
    }


def test_import_evaluation_dataset_versions_and_read_exact_annotations(
    db_session: Session, migrated_database: Settings
) -> None:
    _publish_manual(db_session, migrated_database)
    client = _client(db_session, migrated_database)
    headers = _auth(client)
    source = {"source_knowledge_base_id": "default"}

    csv_preview = client.post(
        f"{DATASETS}/validate",
        data=source,
        files=_csv(ANSWER, NO_ANSWER),
        headers=headers,
    )
    xlsx_preview = client.post(
        f"{DATASETS}/validate",
        data=source,
        files=_xlsx(ANSWER, NO_ANSWER),
        headers=headers,
    )
    assert csv_preview.status_code == xlsx_preview.status_code == 200
    assert csv_preview.json()["data"] == xlsx_preview.json()["data"]

    created = client.post(
        DATASETS,
        data={**source, "name": "测试服务评测集"},
        files=_xlsx(ANSWER, NO_ANSWER),
        headers=headers,
    )
    assert created.status_code == 201, created.json()
    dataset_id = cast(str, created.json()["data"]["id"])
    first = created.json()["data"]["latest_version"]
    assert first["version_number"] == 1
    assert first["case_count"] == 2
    assert first["source_knowledge_base_id"] == "default"
    version_url = f"{DATASETS}/{dataset_id}/versions"
    edited = ANSWER.replace("测试报告保留多久？", "报告会保存多少天？")
    updated = client.post(version_url, data=source, files=_csv(edited), headers=headers)
    assert updated.status_code == 201, updated.json()
    second = updated.json()["data"]
    assert second["version_number"] == 2
    assert second["content_digest"] != first["content_digest"]
    assert [
        item["version_number"]
        for item in client.get(version_url, headers=headers).json()["data"]["items"]
    ] == [2, 1]
    assert (
        client.get(DATASETS, headers=headers).json()["data"]["items"][0][
            "latest_version"
        ]["version_number"]
        == 2
    )

    cases_url = f"{version_url}/{first['id']}/cases"
    paged = client.get(cases_url, params={"offset": 0, "limit": 1}, headers=headers)
    assert paged.status_code == 200
    assert paged.json()["data"]["total"] == 2
    case = paged.json()["data"]["items"][0]
    assert case["user_input"] == "测试报告保留多久？"
    assert case["case_id"] == "Q01"
    assert case["reference"] == "14 天"

    retired = client.post(
        "/api/v1/admin/documents/evaluation-manual/deactivate", headers=headers
    )
    assert retired.status_code == 200, retired.json()
    history = client.get(cases_url, headers=headers)
    assert history.status_code == 200
    assert history.headers["Cache-Control"] == "no-store"
    assert history.json()["data"]["items"][0] == {
        "case_id": "Q01",
        "status": "restricted",
        "reason": "source_unavailable",
    }
    assert (
        history.json()["data"]["items"][1]["user_input"]
        == "测试服务的周末值班电话是什么？"
    )


@pytest.mark.parametrize(
    ("rows", "expected_row", "expected_field"),
    [
        ((NO_ANSWER, NO_ANSWER), "3", "case_id"),
        ((ANSWER,), "2", "expected_document"),
        ((NO_ANSWER.replace(",,,,", ",包含依据,,,"),), "2", "reference"),
        ((NO_ANSWER.replace("Q02", "Q\x00"),), "2", "1"),
    ],
)
def test_evaluation_preview_reports_row_and_column(
    db_session: Session,
    migrated_database: Settings,
    rows: tuple[str, ...],
    expected_row: str,
    expected_field: str,
) -> None:
    client = _client(db_session, migrated_database)
    response = client.post(
        f"{DATASETS}/validate",
        data={"source_knowledge_base_id": "default"},
        files=_csv(*rows),
        headers=_auth(client),
    )
    assert response.status_code == 422, response.json()
    assert response.json()["data"]["errors"][0]["loc"] == [
        "body",
        "file",
        expected_row,
        expected_field,
    ]


def test_evaluation_preview_validates_aliases_and_unique_published_evidence(
    db_session: Session, migrated_database: Settings
) -> None:
    _publish_manual(db_session, migrated_database)
    client = _client(db_session, migrated_database)
    headers = _auth(client)
    source = {"source_knowledge_base_id": "default"}
    path = f"{DATASETS}/validate"
    aliases = (
        "case_id,question,ground_truth,expected_document,"
        "evidence_anchor,expected_no_answer"
    )
    alias_content = (aliases + "\n" + ANSWER + "\n").encode()
    result = client.post(
        path,
        data=source,
        files={"file": ("alias.csv", alias_content, "text/csv")},
        headers=headers,
    )
    assert result.status_code == 200, result.json()
    assert result.json()["data"]["case_count"] == 1

    conflict = (aliases + ",问题\n" + ANSWER + ",冲突\n").encode()
    result = client.post(
        path,
        data=source,
        files={"file": ("alias.csv", conflict, "text/csv")},
        headers=headers,
    )
    assert result.status_code == 422, result.json()
    assert result.json()["data"]["errors"][0]["loc"] == [
        "body",
        "file",
        "1",
        "user_input",
    ]

    result = client.post(
        path,
        data=source,
        files=_csv(ANSWER.replace("报告保留 14 天", "并不存在的原文")),
        headers=headers,
    )
    assert result.status_code == 422, result.json()
    assert result.json()["data"]["errors"][0]["loc"][-2:] == ["2", "evidence_anchor"]

    _publish_manual(db_session, migrated_database, "evaluation-manual-duplicate")
    result = client.post(path, data=source, files=_csv(ANSWER), headers=headers)
    assert result.status_code == 422, result.json()
    assert result.json()["data"]["errors"][0]["loc"][-2:] == ["2", "expected_document"]


@pytest.mark.parametrize(
    "endpoint", [DATASETS, f"{DATASETS}/validate", f"{DATASETS}/placeholder/versions"]
)
def test_evaluation_upload_endpoints_limit_file_and_streamed_body(
    db_session: Session,
    migrated_database: Settings,
    endpoint: str,
) -> None:
    client = _client(db_session, replace(migrated_database, preview_max_bytes=128))
    headers = _auth(client)
    fields = {"name": "Limits", "source_knowledge_base_id": "default"}
    oversized = client.post(
        endpoint,
        data=fields,
        files={"file": ("cases.csv", b"x" * 129)},
        headers=headers,
    )
    assert oversized.status_code == 413
    assert oversized.json()["code"] == 40001
    assert oversized.json()["data"]["errors"][0]["loc"] == ["body", "file"]

    block = b"x" * (512 * 1024)
    blocks = (block, block, b"x" * 129)
    for body in (b"".join(blocks), iter(blocks)):
        rejected = client.post(
            endpoint,
            content=body,
            headers={
                **headers,
                "Content-Type": "multipart/form-data; boundary=eval-boundary",
            },
        )
        assert rejected.status_code == 413
        assert rejected.json()["code"] == 40001
        assert rejected.json()["data"]["errors"][0]["loc"] == ["body"]


def test_xlsx_formulas_and_sparse_dimensions_are_rejected(
    db_session: Session,
    migrated_database: Settings,
) -> None:
    client = _client(db_session, replace(migrated_database, evaluation_max_cases=2))
    headers = _auth(client)
    source = {"source_knowledge_base_id": "default"}
    formula = client.post(
        f"{DATASETS}/validate",
        data=source,
        files=_xlsx("Q02,=1+1,,,,是"),
        headers=headers,
    )
    assert formula.status_code == 422
    assert formula.json()["data"]["errors"][0]["loc"] == ["body", "file", "2", "2"]

    workbook = Workbook()
    output = BytesIO()
    try:
        sheet = workbook.active
        assert sheet is not None
        sheet.append(HEADERS.split(","))
        sheet.cell(row=50000, column=1, value="Q02")
        workbook.save(output)
    finally:
        workbook.close()

    sparse = client.post(
        f"{DATASETS}/validate",
        data=source,
        files={"file": ("cases.xlsx", output.getvalue())},
        headers=headers,
    )
    assert sparse.status_code == 413
    assert sparse.json()["code"] == 40001
    assert sparse.json()["data"]["errors"][0]["loc"] == ["body", "file", "22", "file"]


def test_evaluation_rows_and_office_member_budget_are_bounded(
    db_session: Session,
    migrated_database: Settings,
) -> None:
    client = _client(db_session, replace(migrated_database, evaluation_max_cases=1))
    headers = _auth(client)
    body = {"source_knowledge_base_id": "default"}
    too_many = client.post(
        f"{DATASETS}/validate",
        data=body,
        headers=headers,
        files=_csv(NO_ANSWER, NO_ANSWER.replace("Q02", "Q03")),
    )
    assert too_many.status_code == 413

    wide = ",".join(["Q02"] * 33)
    assert (
        client.post(
            f"{DATASETS}/validate", data=body, headers=headers, files=_csv(wide)
        ).status_code
        == 413
    )
    long_cell = "Q02," + ("a" * 8001) + ",,,,是"
    assert (
        client.post(
            f"{DATASETS}/validate", data=body, headers=headers, files=_csv(long_cell)
        ).status_code
        == 413
    )

    workbook = Workbook()
    wide_excel = BytesIO()
    try:
        sheet = workbook.active
        assert sheet is not None
        sheet.append([*HEADERS.split(","), *(f"note {i}" for i in range(27))])
        sheet.append(["Q02", "Who is on call?", "", "", "", True, "x" * 8001])
        workbook.save(wide_excel)
    finally:
        workbook.close()
    accepted = client.post(
        f"{DATASETS}/validate",
        data=body,
        headers=headers,
        files={"file": ("cases.xlsx", wide_excel.getvalue())},
    )
    assert accepted.status_code == 200, accepted.json()
    assert accepted.json()["data"]["case_count"] == 1

    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as workbook:
        for index in range(2049):
            workbook.writestr(f"part{index}.xml", "")
    assert (
        client.post(
            f"{DATASETS}/validate",
            data=body,
            headers=headers,
            files={"file": ("cases.xlsx", output.getvalue())},
        ).status_code
        == 413
    )


def test_evaluation_dataset_versions_allocate_distinct_numbers_concurrently(
    db_session: Session,
    migrated_database: Settings,
) -> None:
    client = _client(db_session, migrated_database)
    headers = _auth(client)
    source = {"source_knowledge_base_id": "default"}
    created = client.post(
        DATASETS,
        data={**source, "name": "Version race"},
        headers=headers,
        files=_csv(NO_ANSWER),
    )
    assert created.status_code == 201
    dataset_id = cast(str, created.json()["data"]["id"])
    url = f"{DATASETS}/{dataset_id}/versions"

    def import_version() -> int:
        response = client.post(url, data=source, headers=headers, files=_csv(NO_ANSWER))
        assert response.status_code == 201, response.json()
        return cast(int, response.json()["data"]["version_number"])

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = [executor.submit(import_version) for _ in range(2)]
        assert sorted(item.result(timeout=10) for item in results) == [2, 3]
    assert [
        item["version_number"]
        for item in client.get(url, headers=headers).json()["data"]["items"]
    ] == [3, 2, 1]


def test_dataset_source_revocation_hides_no_answer_cases(
    db_session: Session,
    migrated_database: Settings,
) -> None:
    client = _client(db_session, migrated_database)
    headers = _auth(client)
    created = client.post(
        DATASETS,
        data={"name": "Scoped dataset", "source_knowledge_base_id": "default"},
        headers=headers,
        files=_csv(NO_ANSWER),
    )
    assert created.status_code == 201
    data = created.json()["data"]
    path = f"{DATASETS}/{data['id']}/versions/{data['latest_version']['id']}/cases"
    assert client.get(path, headers=headers).status_code == 200

    kb = db_session.get(KnowledgeBase, "default")
    assert kb is not None
    kb.status = "inactive"
    db_session.commit()
    restricted = client.get(path, headers=headers)
    assert restricted.status_code == 403
    assert "周末值班电话" not in restricted.text
    assert client.get(DATASETS, headers=headers).json()["data"]["items"] == []
    assert (
        client.get(
            DATASETS, params={"dataset_id": data["id"]}, headers=headers
        ).status_code
        == 403
    )


def test_evaluation_dataset_openapi_documents_protected_uploads(
    migrated_database: Settings,
) -> None:
    schema = create_app(settings=migrated_database).openapi()["paths"]
    for route in (
        DATASETS,
        f"{DATASETS}/validate",
        f"{DATASETS}/{{dataset_id}}/versions",
    ):
        post = schema[route]["post"]
        assert post["security"] == [{"Bearer": []}]
        assert "multipart/form-data" in post["requestBody"]["content"]
        assert {"401", "403", "413", "422"}.issubset(post["responses"])
