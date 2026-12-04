"""API tests for admin Job list filters and pagination."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from rag_anchor.app import create_app
from rag_anchor.config import get_settings
from rag_anchor.db.models import Job, KnowledgeBase
from rag_anchor.db.session import create_engine, create_session_factory


class ResponseLike(Protocol):
    status_code: int

    def json(self) -> Any: ...


class ClientLike(Protocol):
    def get(self, url: str, headers: dict[str, str] | None = None) -> ResponseLike: ...

    def post(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> ResponseLike: ...


@pytest.fixture()
def client(db_session: Session) -> tuple[ClientLike, Any]:
    # Shared fixture clears all FK-dependent rows before legacy setup.
    del db_session
    settings = get_settings()
    factory = create_session_factory(engine=create_engine(settings), settings=settings)
    session = factory()
    try:
        session.execute(text("DELETE FROM document_previews"))
        session.execute(text("DELETE FROM admin_tokens"))
        session.execute(text("DELETE FROM admins"))
        session.execute(text("DELETE FROM jobs"))
        session.commit()
    finally:
        session.close()
    http = cast(
        ClientLike,
        TestClient(create_app(settings=settings, session_factory=factory)),
    )
    return http, factory


def _token(client: ClientLike) -> str:
    response = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": f"admin-{uuid4().hex[:8]}", "password": "local-admin-pass-1"},
    )
    assert response.status_code == 200, response.json()
    return cast(str, response.json()["data"]["token"])


def test_jobs_list_requires_auth(client: tuple[ClientLike, Any]) -> None:
    http, _ = client
    assert http.get("/api/v1/admin/jobs").status_code == 401


def test_jobs_list_filters_ordering_and_pagination(
    client: tuple[ClientLike, Any],
) -> None:
    http, factory = client
    token = _token(http)
    headers = {"Authorization": f"Bearer {token}"}
    kb_a = f"kb-a-{uuid4().hex[:8]}"
    kb_b = f"kb-b-{uuid4().hex[:8]}"
    now = datetime.now(UTC)

    session = factory()
    try:
        session.add(KnowledgeBase(id=kb_a, name=f"Name {kb_a}", status="active"))
        session.add(KnowledgeBase(id=kb_b, name=f"Name {kb_b}", status="active"))
        session.flush()
        rows = [
            (
                "job-1",
                "reindex_knowledge_base",
                "pending",
                kb_a,
                now - timedelta(minutes=3),
            ),
            (
                "job-2",
                "sync_knowledge_base",
                "running",
                kb_a,
                now - timedelta(minutes=2),
            ),
            (
                "job-3",
                "reindex_document",
                "failed",
                kb_b,
                now - timedelta(minutes=1),
            ),
            (
                "job-4",
                "reindex_knowledge_base",
                "succeeded",
                kb_b,
                now,
            ),
        ]
        for job_id, kind, status, kb_id, created in rows:
            session.add(
                Job(
                    id=job_id,
                    kind=kind,
                    status=status,
                    knowledge_base_id=kb_id,
                    document_id=None,
                    created_at=created,
                )
            )
        session.commit()
    finally:
        session.close()

    listed = http.get("/api/v1/admin/jobs", headers=headers)
    assert listed.status_code == 200, listed.json()
    payload = listed.json()["data"]
    assert payload["total"] == 4
    assert payload["offset"] == 0
    assert payload["limit"] == 50
    ids = [item["id"] for item in payload["items"]]
    assert ids == ["job-4", "job-3", "job-2", "job-1"]

    by_kb = http.get(
        f"/api/v1/admin/jobs?knowledge_base_id={kb_a}",
        headers=headers,
    )
    assert by_kb.status_code == 200
    assert {item["id"] for item in by_kb.json()["data"]["items"]} == {"job-1", "job-2"}

    by_kind = http.get(
        "/api/v1/admin/jobs?kind=sync_knowledge_base",
        headers=headers,
    )
    assert by_kind.status_code == 200
    assert [item["id"] for item in by_kind.json()["data"]["items"]] == ["job-2"]

    by_status = http.get(
        "/api/v1/admin/jobs?status=failed",
        headers=headers,
    )
    assert by_status.status_code == 200
    assert [item["id"] for item in by_status.json()["data"]["items"]] == ["job-3"]

    page = http.get("/api/v1/admin/jobs?offset=1&limit=2", headers=headers)
    assert page.status_code == 200
    page_data = page.json()["data"]
    assert page_data["total"] == 4
    assert [item["id"] for item in page_data["items"]] == ["job-3", "job-2"]


def test_jobs_list_validation_and_no_retry_route(
    client: tuple[ClientLike, Any],
) -> None:
    http, _ = client
    token = _token(http)
    headers = {"Authorization": f"Bearer {token}"}

    assert http.get("/api/v1/admin/jobs?offset=-1", headers=headers).status_code == 422
    assert http.get("/api/v1/admin/jobs?limit=101", headers=headers).status_code == 422
    assert (
        http.get("/api/v1/admin/jobs?kind=not-a-kind", headers=headers).status_code
        == 422
    )
    assert (
        http.get(
            "/api/v1/admin/jobs?status=cancel_requested", headers=headers
        ).status_code
        == 422
    )

    # No user-triggered retry HTTP endpoint.
    schema = http.get("/openapi.json").json()
    paths = schema["paths"]
    assert "/api/v1/admin/jobs" in paths
    assert "get" in paths["/api/v1/admin/jobs"]
    assert "/api/v1/admin/jobs/{job_id}/retry" not in paths
    assert "/api/v1/admin/jobs/retry" not in paths
    retry_post = http.post("/api/v1/admin/jobs/job-1/retry", headers=headers)
    assert retry_post.status_code in {404, 405}
