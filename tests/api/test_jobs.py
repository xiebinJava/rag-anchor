"""API tests for reindex jobs (sync executor)."""

from __future__ import annotations

import os
from typing import Any, Protocol, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

# Force sync jobs before app import paths resolve settings in fixture.
os.environ["RAG_ANCHOR_JOBS_SYNC"] = "1"

from rag_anchor.app import create_app
from rag_anchor.config import get_settings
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


@pytest.fixture()
def client(db_session: Session) -> ClientLike:
    # Shared fixture clears all FK-dependent rows before legacy setup.
    del db_session
    # Rebuild settings so jobs_sync picks up the env var.
    from rag_anchor.config import Settings as SettingsCls

    base = get_settings()
    settings = SettingsCls(
        database_url=base.database_url,
        default_knowledge_base_id=base.default_knowledge_base_id,
        chunk_size=base.chunk_size,
        chunk_overlap=base.chunk_overlap,
        chunk_min_size=base.chunk_min_size,
        chunk_max_size=base.chunk_max_size,
        embedding_provider=base.embedding_provider,
        embedding_dimensions=base.embedding_dimensions,
        embedding_model_key=base.embedding_model_key,
        embedding_version=base.embedding_version,
        embedding_batch_size=base.embedding_batch_size,
        answer_provider=base.answer_provider,
        ready_check_ttl_seconds=0,
        admin_token_ttl_hours=base.admin_token_ttl_hours,
        jobs_sync=True,
    )
    factory = create_session_factory(engine=create_engine(settings), settings=settings)
    session = factory()
    try:
        session.execute(text("DELETE FROM document_previews"))
        session.execute(text("DELETE FROM admin_tokens"))
        session.execute(text("DELETE FROM admins"))
        session.execute(text("DELETE FROM sync_runs"))
        session.execute(text("DELETE FROM jobs"))
        session.commit()
    finally:
        session.close()
    return cast(
        ClientLike, TestClient(create_app(settings=settings, session_factory=factory))
    )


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


def test_reindex_requires_auth(client: ClientLike) -> None:
    response = client.post("/api/v1/admin/knowledge-bases/default/reindex")
    assert response.status_code == 401


def test_reindex_knowledge_base_returns_202_and_reaches_terminal(
    client: ClientLike,
) -> None:
    token = _token(client)
    headers = {"Authorization": f"Bearer {token}"}

    accepted = client.post(
        "/api/v1/admin/knowledge-bases/default/reindex",
        headers=headers,
    )
    assert accepted.status_code == 202, accepted.json()
    payload = accepted.json()
    assert payload["code"] == 10000
    job_id = payload["data"]["id"]
    assert payload["data"]["kind"] == "reindex_knowledge_base"

    # Sync executor finishes before response returns after submit; status may
    # already be succeeded/failed depending on whether the KB has revisions.
    status = client.get(f"/api/v1/admin/jobs/{job_id}", headers=headers)
    assert status.status_code == 200
    body = status.json()["data"]
    assert body["id"] == job_id
    assert body["status"] in {"succeeded", "failed"}
    if body["status"] == "failed":
        assert body["error_message"]


def test_get_unknown_job_returns_404(client: ClientLike) -> None:
    token = _token(client)
    response = client.get(
        "/api/v1/admin/jobs/does-not-exist",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 404
    assert response.json()["code"] == 40401
