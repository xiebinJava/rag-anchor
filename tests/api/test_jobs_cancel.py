"""API tests for job cancel."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

os.environ["RAG_ANCHOR_JOBS_SYNC"] = "0"

from rag_anchor.app import create_app
from rag_anchor.config import Settings, get_settings
from rag_anchor.db.models import Job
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
def app_bundle(db_session: Session) -> tuple[ClientLike, sessionmaker[Session]]:
    # Shared fixture clears all FK-dependent rows before legacy setup.
    del db_session
    base = get_settings()
    settings = Settings(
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
        jobs_sync=False,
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
    client = cast(
        ClientLike, TestClient(create_app(settings=settings, session_factory=factory))
    )
    return client, factory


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


def test_cancel_pending_job(
    app_bundle: tuple[ClientLike, sessionmaker[Session]],
) -> None:
    client, _factory = app_bundle
    token = _token(client)
    headers = {"Authorization": f"Bearer {token}"}

    accepted = client.post(
        "/api/v1/admin/knowledge-bases/default/reindex",
        headers=headers,
    )
    assert accepted.status_code == 202, accepted.json()
    job_id = accepted.json()["data"]["id"]
    assert accepted.json()["data"]["status"] == "pending"

    cancelled = client.post(f"/api/v1/admin/jobs/{job_id}/cancel", headers=headers)
    assert cancelled.status_code == 200, cancelled.json()
    body = cancelled.json()["data"]
    assert body["status"] == "cancelled"
    assert body["finished_at"] is not None

    status = client.get(f"/api/v1/admin/jobs/{job_id}", headers=headers)
    assert status.json()["data"]["status"] == "cancelled"


def test_cancel_running_sets_request_flag(
    app_bundle: tuple[ClientLike, sessionmaker[Session]],
) -> None:
    client, factory = app_bundle
    token = _token(client)
    headers = {"Authorization": f"Bearer {token}"}

    accepted = client.post(
        "/api/v1/admin/knowledge-bases/default/reindex",
        headers=headers,
    )
    job_id = accepted.json()["data"]["id"]

    with factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        job.status = "running"
        job.attempt = 1
        job.worker_id = "api-test"
        job.started_at = datetime.now(UTC)
        job.lease_expires_at = datetime.now(UTC) + timedelta(seconds=60)
        session.commit()

    cancelled = client.post(f"/api/v1/admin/jobs/{job_id}/cancel", headers=headers)
    assert cancelled.status_code == 200, cancelled.json()
    assert cancelled.json()["data"]["status"] == "running"

    with factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        assert job.cancel_requested_at is not None
        assert job.status == "running"


def test_cancel_terminal_returns_409(
    app_bundle: tuple[ClientLike, sessionmaker[Session]],
) -> None:
    client, factory = app_bundle
    token = _token(client)
    headers = {"Authorization": f"Bearer {token}"}

    accepted = client.post(
        "/api/v1/admin/knowledge-bases/default/reindex",
        headers=headers,
    )
    job_id = accepted.json()["data"]["id"]

    with factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        job.status = "succeeded"
        job.finished_at = datetime.now(UTC)
        session.commit()

    response = client.post(f"/api/v1/admin/jobs/{job_id}/cancel", headers=headers)
    assert response.status_code == 409
    payload = response.json()
    assert payload["code"] == 40902


def test_cancel_requires_auth(
    app_bundle: tuple[ClientLike, sessionmaker[Session]],
) -> None:
    client, _factory = app_bundle
    response = client.post(f"/api/v1/admin/jobs/{uuid4()}/cancel")
    assert response.status_code == 401
