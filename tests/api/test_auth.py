"""API tests for admin auth bootstrap/login/logout."""

from __future__ import annotations

from typing import Any, Protocol, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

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


def _unique_username() -> str:
    return f"admin-{uuid4().hex[:10]}"


@pytest.fixture()
def client() -> ClientLike:
    settings = get_settings()
    factory = create_session_factory(engine=create_engine(settings), settings=settings)
    # Isolate auth rows between tests without wiping RAG demo data entirely.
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


def test_me_requires_auth(client: ClientLike) -> None:
    response = client.get("/api/v1/auth/me")
    assert response.status_code == 401
    payload = response.json()
    assert payload["code"] == 40101


def test_bootstrap_login_logout_flow(client: ClientLike) -> None:
    username = _unique_username()
    password = "local-admin-pass-1"

    first = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": username, "password": password},
    )
    assert first.status_code == 200, first.json()
    token = first.json()["data"]["token"]
    assert token

    second = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "other", "password": "another-strong-pass"},
    )
    assert second.status_code == 409

    bad = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": "totally-wrong-pass"},
    )
    assert bad.status_code == 401

    login = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert login.status_code == 200
    login_token = login.json()["data"]["token"]

    me = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {login_token}"},
    )
    assert me.status_code == 200
    assert me.json()["data"]["username"] == username

    logout = client.post(
        "/api/v1/auth/logout",
        headers={"Authorization": f"Bearer {login_token}"},
    )
    assert logout.status_code == 200

    me_after = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {login_token}"},
    )
    assert me_after.status_code == 401


def test_bootstrap_rejects_placeholder_password(client: ClientLike) -> None:
    response = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": _unique_username(), "password": "replace-before-start"},
    )
    assert response.status_code == 422


def test_query_remains_public_without_admin_token(client: ClientLike) -> None:
    # Auth tables cleared; query must not require admin (may 409 if no index).
    response = client.post(
        "/api/v1/query",
        json={"question": "Which database does RAGAnchor use?", "top_k": 3},
    )
    assert response.status_code in {200, 409, 503}


def test_bootstrap_concurrent_creates_single_admin() -> None:
    """Two racing bootstraps with different usernames must yield one admin."""

    import threading

    from sqlalchemy import func, select

    from rag_anchor.auth.service import AuthService
    from rag_anchor.db.models import Admin

    settings = get_settings()
    factory = create_session_factory(engine=create_engine(settings), settings=settings)
    setup = factory()
    try:
        setup.execute(text("DELETE FROM document_previews"))
        setup.execute(text("DELETE FROM admin_tokens"))
        setup.execute(text("DELETE FROM admins"))
        setup.commit()
    finally:
        setup.close()

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    lock = threading.Lock()

    def worker(username: str) -> None:
        session = factory()
        try:
            barrier.wait(timeout=5)
            service = AuthService(session, token_ttl_hours=1.0)
            try:
                service.bootstrap(username, "local-admin-pass-1")
                session.commit()
                with lock:
                    outcomes.append("ok")
            except Exception as exc:  # noqa: BLE001
                session.rollback()
                with lock:
                    outcomes.append(type(exc).__name__)
        finally:
            session.close()

    threads = [
        threading.Thread(target=worker, args=("admin-race-a",)),
        threading.Thread(target=worker, args=("admin-race-b",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert outcomes.count("ok") == 1, outcomes
    assert "ConflictError" in outcomes, outcomes

    verify = factory()
    try:
        count = int(verify.scalar(select(func.count()).select_from(Admin)) or 0)
        assert count == 1
    finally:
        verify.close()
