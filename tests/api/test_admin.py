"""API tests for admin knowledge-base and document control plane."""

from __future__ import annotations

from typing import Any, Protocol, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from rag_anchor.app import create_app
from rag_anchor.config import get_settings
from rag_anchor.db.models import Chunk, Document, DocumentRevision, KnowledgeBase
from rag_anchor.db.session import create_engine, create_session_factory


class ResponseLike(Protocol):
    status_code: int

    def json(self) -> Any: ...


class ClientLike(Protocol):
    def get(self, url: str, headers: dict[str, str] | None = None) -> ResponseLike: ...

    def post(
        self,
        url: str,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> ResponseLike: ...

    def delete(
        self, url: str, headers: dict[str, str] | None = None
    ) -> ResponseLike: ...


@pytest.fixture()
def client() -> ClientLike:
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
    app = create_app(settings=settings, session_factory=factory)
    return cast(ClientLike, TestClient(app))


def _bootstrap(client: ClientLike) -> str:
    username = f"admin-{uuid4().hex[:8]}"
    password = "local-admin-pass-1"
    response = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200, response.json()
    return cast(str, response.json()["data"]["token"])


def test_admin_routes_require_auth(client: ClientLike) -> None:
    assert client.get("/api/v1/admin/knowledge-bases").status_code == 401
    assert (
        client.post(
            "/api/v1/admin/knowledge-bases",
            json={"name": "X"},
        ).status_code
        == 401
    )


def test_admin_list_and_create_knowledge_base(client: ClientLike) -> None:
    token = _bootstrap(client)
    headers = {"Authorization": f"Bearer {token}"}

    listed = client.get("/api/v1/admin/knowledge-bases", headers=headers)
    assert listed.status_code == 200
    assert isinstance(listed.json()["data"], list)

    kb_name = f"Name {uuid4().hex[:8]}"
    created = client.post(
        "/api/v1/admin/knowledge-bases",
        headers=headers,
        json={"name": kb_name, "description": "Product documentation."},
    )
    assert created.status_code == 200, created.json()
    kb_id = created.json()["data"]["id"]
    assert kb_id.isdigit()
    assert created.json()["data"]["name"] == kb_name
    assert created.json()["data"]["description"] == "Product documentation."
    assert created.json()["data"]["status"] == "active"

    conflict = client.post(
        "/api/v1/admin/knowledge-bases",
        headers=headers,
        json={"name": kb_name},
    )
    assert conflict.status_code == 409

    deactivated = client.post(
        f"/api/v1/admin/knowledge-bases/{kb_id}/deactivate",
        headers=headers,
    )
    assert deactivated.status_code == 200
    assert deactivated.json()["data"]["status"] == "inactive"

    docs = client.get(
        f"/api/v1/admin/knowledge-bases/{kb_id}/documents",
        headers=headers,
    )
    assert docs.status_code == 200
    payload = docs.json()["data"]
    assert payload["total"] == 0
    assert payload["offset"] == 0
    assert payload["limit"] == 50
    assert payload["items"] == []


def test_admin_list_revision_chunks(client: ClientLike) -> None:
    settings = get_settings()
    factory = create_session_factory(engine=create_engine(settings), settings=settings)
    kb_id = f"kb-chunks-{uuid4().hex[:8]}"
    doc_id = f"doc-{uuid4().hex[:8]}"
    rev_id = f"rev-{uuid4().hex[:8]}"
    chunk_a = f"chunk-{uuid4().hex[:8]}"
    chunk_b = f"chunk-{uuid4().hex[:8]}"
    session = factory()
    try:
        session.add(KnowledgeBase(id=kb_id, name=f"Name {kb_id}", status="active"))
        session.flush()
        session.add(
            Document(
                id=doc_id,
                knowledge_base_id=kb_id,
                source_type="local",
                external_id=f"{doc_id}.md",
                title=f"Title {doc_id}",
                source_url=f"file://{doc_id}.md",
                active_revision_id=None,
            )
        )
        session.flush()
        session.add(
            DocumentRevision(
                id=rev_id,
                document_id=doc_id,
                content_hash=f"hash-{rev_id}",
                chunk_config_hash="chunk-cfg-v1",
                status="active",
            )
        )
        session.flush()
        doc = session.get(Document, doc_id)
        assert doc is not None
        doc.active_revision_id = rev_id
        session.add(
            Chunk(
                id=chunk_a,
                revision_id=rev_id,
                position=0,
                text="alpha chunk body",
                token_count=3,
                metadata_json={"section": "a"},
            )
        )
        session.add(
            Chunk(
                id=chunk_b,
                revision_id=rev_id,
                position=1,
                text="beta chunk body",
                token_count=3,
                metadata_json={"section": "b"},
            )
        )
        session.commit()
    finally:
        session.close()

    token = _bootstrap(client)
    headers = {"Authorization": f"Bearer {token}"}

    missing = client.get(
        "/api/v1/admin/revisions/does-not-exist/chunks",
        headers=headers,
    )
    assert missing.status_code == 404

    listed = client.get(
        f"/api/v1/admin/revisions/{rev_id}/chunks",
        headers=headers,
    )
    assert listed.status_code == 200, listed.json()
    payload = listed.json()["data"]
    assert payload["revision_id"] == rev_id
    assert payload["total"] == 2
    assert payload["offset"] == 0
    assert payload["limit"] == 50
    assert [item["id"] for item in payload["items"]] == [chunk_a, chunk_b]
    assert payload["items"][0]["content"] == "alpha chunk body"
    assert payload["items"][0]["position"] == 0
    assert payload["items"][0]["metadata"] == {"section": "a"}

    page = client.get(
        f"/api/v1/admin/revisions/{rev_id}/chunks?limit=1&offset=1",
        headers=headers,
    )
    assert page.status_code == 200, page.json()
    page_data = page.json()["data"]
    assert page_data["total"] == 2
    assert len(page_data["items"]) == 1
    assert page_data["items"][0]["id"] == chunk_b
