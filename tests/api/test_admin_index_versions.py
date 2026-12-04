"""API tests for knowledge-base index-version listing."""

from __future__ import annotations

from typing import Any, Protocol, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from rag_anchor.app import create_app
from rag_anchor.config import get_settings
from rag_anchor.db.models import IndexVersion, KnowledgeBase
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


INDEX_FIELDS = {
    "id",
    "knowledge_base_id",
    "embedding_version",
    "model_key",
    "chunk_config_hash",
    "status",
    "created_at",
}


@pytest.fixture()
def client() -> tuple[ClientLike, Any]:
    settings = get_settings()
    factory = create_session_factory(engine=create_engine(settings), settings=settings)
    session = factory()
    try:
        session.execute(text("DELETE FROM document_previews"))
        session.execute(text("DELETE FROM admin_tokens"))
        session.execute(text("DELETE FROM admins"))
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


def test_index_versions_require_auth(client: tuple[ClientLike, Any]) -> None:
    http, _ = client
    assert (
        http.get("/api/v1/admin/knowledge-bases/default/index-versions").status_code
        == 401
    )


def test_index_versions_list_fields_filter_and_pagination(
    client: tuple[ClientLike, Any],
) -> None:
    http, factory = client
    token = _token(http)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = f"kb-idx-{uuid4().hex[:8]}"

    session = factory()
    try:
        session.add(KnowledgeBase(id=kb_id, name=f"Name {kb_id}", status="active"))
        session.flush()
        for i, status in enumerate(("building", "active", "failed", "active")):
            session.add(
                IndexVersion(
                    id=f"idx-{kb_id}-{i}",
                    knowledge_base_id=kb_id,
                    embedding_version="emb-v1",
                    model_key="fake-model",
                    chunk_config_hash=f"cfg-{i}",
                    status=status,
                )
            )
        session.commit()
    finally:
        session.close()

    listed = http.get(
        f"/api/v1/admin/knowledge-bases/{kb_id}/index-versions",
        headers=headers,
    )
    assert listed.status_code == 200, listed.json()
    payload = listed.json()["data"]
    assert payload["offset"] == 0
    assert payload["limit"] == 50
    assert payload["total"] == 4
    assert len(payload["items"]) == 4
    for item in payload["items"]:
        assert set(item.keys()) == INDEX_FIELDS
        assert "activated_at" not in item
        assert item["knowledge_base_id"] == kb_id

    # Newest first
    ids = [item["id"] for item in payload["items"]]
    assert ids[0].endswith("-3")

    filtered = http.get(
        f"/api/v1/admin/knowledge-bases/{kb_id}/index-versions?status=active",
        headers=headers,
    )
    assert filtered.status_code == 200
    active_items = filtered.json()["data"]["items"]
    assert len(active_items) == 2
    assert all(item["status"] == "active" for item in active_items)

    page = http.get(
        f"/api/v1/admin/knowledge-bases/{kb_id}/index-versions?offset=1&limit=2",
        headers=headers,
    )
    assert page.status_code == 200
    page_data = page.json()["data"]
    assert page_data["total"] == 4
    assert page_data["offset"] == 1
    assert page_data["limit"] == 2
    assert len(page_data["items"]) == 2


def test_index_versions_pagination_validation(client: tuple[ClientLike, Any]) -> None:
    http, _ = client
    token = _token(http)
    headers = {"Authorization": f"Bearer {token}"}
    assert (
        http.get(
            "/api/v1/admin/knowledge-bases/default/index-versions?offset=-1",
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        http.get(
            "/api/v1/admin/knowledge-bases/default/index-versions?limit=101",
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        http.get(
            "/api/v1/admin/knowledge-bases/default/index-versions?limit=0",
            headers=headers,
        ).status_code
        == 422
    )


def test_index_versions_unknown_kb_404(client: tuple[ClientLike, Any]) -> None:
    http, _ = client
    token = _token(http)
    headers = {"Authorization": f"Bearer {token}"}
    assert (
        http.get(
            "/api/v1/admin/knowledge-bases/missing-kb/index-versions",
            headers=headers,
        ).status_code
        == 404
    )
