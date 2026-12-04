"""API tests for sync enqueue (202 + job_id)."""

from __future__ import annotations

import os
from typing import Any, Protocol, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

os.environ["RAG_ANCHOR_JOBS_SYNC"] = "1"

from rag_anchor.app import create_app
from rag_anchor.config import Settings, get_settings
from rag_anchor.db.session import create_engine, create_session_factory
from rag_anchor.sources.remote import FIXTURE_SOURCE_TYPE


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

    def put(
        self,
        url: str,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> ResponseLike: ...


@pytest.fixture()
def client(db_session: Session) -> ClientLike:
    # Shared fixture clears all FK-dependent rows before legacy setup.
    del db_session
    base = get_settings()
    settings = Settings(
        database_url=base.database_url,
        default_knowledge_base_id=base.default_knowledge_base_id,
        chunk_size=64,
        chunk_overlap=8,
        chunk_min_size=4,
        chunk_max_size=120,
        embedding_provider=base.embedding_provider,
        embedding_dimensions=8,
        embedding_model_key=base.embedding_model_key,
        embedding_version=base.embedding_version,
        embedding_batch_size=4,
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
        session.execute(text("DELETE FROM knowledge_source_bindings"))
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


def test_sync_returns_202_and_job_id(client: ClientLike) -> None:
    token = _token(client)
    headers = {"Authorization": f"Bearer {token}"}
    replaced = client.put(
        "/api/v1/admin/knowledge-bases/default/source-bindings",
        headers=headers,
        json={
            "bindings": [
                {
                    "source_type": FIXTURE_SOURCE_TYPE,
                    "source_space_id": "demo-space",
                    "source_root_id": None,
                    "enabled": True,
                }
            ]
        },
    )
    assert replaced.status_code == 200, replaced.json()

    accepted = client.post(
        "/api/v1/admin/knowledge-bases/default/sync",
        headers=headers,
    )
    assert accepted.status_code == 202, accepted.json()
    payload = accepted.json()
    assert payload["code"] == 10000
    assert payload["data"]["kind"] == "sync_knowledge_base"
    job_id = payload["data"]["id"]

    status = client.get(f"/api/v1/admin/jobs/{job_id}", headers=headers)
    assert status.status_code == 200
    assert status.json()["data"]["status"] in {"succeeded", "failed"}

    runs = client.get(
        "/api/v1/admin/knowledge-bases/default/sync-runs",
        headers=headers,
    )
    assert runs.status_code == 200
    items = cast(list[Any], runs.json()["data"])
    assert isinstance(items, list)
    assert len(items) >= 1


def test_list_sync_runs_unknown_kb_returns_404(client: ClientLike) -> None:
    token = _token(client)
    headers = {"Authorization": f"Bearer {token}"}
    response = client.get(
        "/api/v1/admin/knowledge-bases/does-not-exist/sync-runs",
        headers=headers,
    )
    assert response.status_code == 404
    assert response.json()["code"] == 40401
