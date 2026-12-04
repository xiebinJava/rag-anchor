"""API tests for knowledge source bindings."""

from __future__ import annotations

from typing import Any, Protocol, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from rag_anchor.app import create_app
from rag_anchor.config import get_settings
from rag_anchor.db.session import create_engine, create_session_factory


class ResponseLike(Protocol):
    status_code: int

    def json(self) -> Any: ...


class ClientLike(Protocol):
    def get(self, url: str, headers: dict[str, str] | None = None) -> ResponseLike: ...

    def put(
        self,
        url: str,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> ResponseLike: ...

    def post(
        self,
        url: str,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> ResponseLike: ...


@pytest.fixture()
def client(db_session: Session) -> ClientLike:
    # Shared fixture clears all FK-dependent rows before legacy setup.
    del db_session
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


def _token(client: ClientLike) -> str:
    response = client.post(
        "/api/v1/auth/bootstrap",
        json={
            "username": f"admin-{uuid4().hex[:8]}",
            "password": "local-admin-pass-1",
        },
    )
    assert response.status_code == 200, response.json()
    return cast(str, response.json()["data"]["token"])


def test_source_bindings_require_auth(client: ClientLike) -> None:
    response = client.get("/api/v1/admin/knowledge-bases/default/source-bindings")
    assert response.status_code == 401


def test_replace_and_list_source_bindings(client: ClientLike) -> None:
    token = _token(client)
    headers = {"Authorization": f"Bearer {token}"}
    url = "/api/v1/admin/knowledge-bases/default/source-bindings"

    replaced = client.put(
        url,
        headers=headers,
        json={
            "bindings": [
                {
                    "source_type": "local_file",
                    "source_space_id": "/tmp/fixtures",
                    "source_root_id": None,
                    "enabled": True,
                }
            ]
        },
    )
    assert replaced.status_code == 200, replaced.json()
    assert len(replaced.json()["data"]) == 1
    assert replaced.json()["data"][0]["source_type"] == "local_file"

    listed = client.get(url, headers=headers)
    assert listed.status_code == 200
    assert len(listed.json()["data"]) == 1

    cleared = client.put(url, headers=headers, json={"bindings": []})
    assert cleared.status_code == 200
    assert cleared.json()["data"] == []
