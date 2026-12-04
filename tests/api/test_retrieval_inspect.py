"""HTTP tests for admin retrieval inspect diagnostics."""

from __future__ import annotations

from typing import Any, Protocol, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from rag_anchor.app import build_fixture_query_service, create_app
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
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> ResponseLike: ...


FORBIDDEN_CHANNEL_KEYS = {
    "keyword_score",
    "vector_score",
    "keyword_rank",
    "vector_rank",
    "channel_scores",
    "keyword_scores",
    "vector_scores",
}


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
    app = create_app(
        build_fixture_query_service(),
        settings=settings,
        session_factory=factory,
    )
    return cast(ClientLike, TestClient(app))


def _token(client: ClientLike) -> str:
    response = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": f"admin-{uuid4().hex[:8]}", "password": "local-admin-pass-1"},
    )
    assert response.status_code == 200, response.json()
    return cast(str, response.json()["data"]["token"])


def test_retrieval_inspect_requires_admin_token(client: ClientLike) -> None:
    response = client.post(
        "/api/v1/admin/retrieval/inspect",
        json={"question": "Which database does RAGAnchor use?"},
    )
    assert response.status_code == 401


def test_retrieval_inspect_rejects_invalid_bounds(client: ClientLike) -> None:
    headers = {"Authorization": f"Bearer {_token(client)}"}
    for body in (
        {"question": "database", "top_k": 0},
        {"question": "database", "top_k": 6},
        {"question": "database", "candidate_k": 0},
        {"question": "database", "candidate_k": 51},
        {"question": ""},
        {"question": "   "},
    ):
        response = client.post(
            "/api/v1/admin/retrieval/inspect",
            json=body,
            headers=headers,
        )
        assert response.status_code == 422, body


def test_retrieval_inspect_returns_server_diagnostics(client: ClientLike) -> None:
    headers = {"Authorization": f"Bearer {_token(client)}"}
    response = client.post(
        "/api/v1/admin/retrieval/inspect",
        json={
            "question": "Which database does RAGAnchor use?",
            "top_k": 3,
        },
        headers=headers,
    )
    assert response.status_code == 200, response.json()
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] == 10000
    assert payload["trace_id"]
    data = payload["data"]
    assert data["candidate_k"] == 20
    assert data["top_k"] == 3
    assert isinstance(data["latency_ms"], (int, float))
    assert data["latency_ms"] >= 0
    assert data["retriever_version"]
    assert "total_candidates" in data
    assert isinstance(data["total_candidates"], int)
    assert "no_match" in data
    assert "no_answer" in data
    assert "items" in data
    assert "citations" in data
    assert "embedding_provider" in data
    assert "embedding_model_key" in data
    assert "embedding_version" in data

    for item in data["items"]:
        for key in (
            "document_id",
            "revision_id",
            "title",
            "source_url",
            "chunk_id",
            "position",
            "snippet",
            "score",
            "rank",
            "cited",
        ):
            assert key in item, key
        assert FORBIDDEN_CHANNEL_KEYS.isdisjoint(item.keys())
        assert isinstance(item["cited"], bool)
        assert isinstance(item["rank"], int)
        assert item["rank"] >= 1

    for citation in data["citations"]:
        for key in (
            "document_id",
            "revision_id",
            "title",
            "source_url",
            "chunk_id",
            "position",
            "snippet",
        ):
            assert key in citation, key
        assert FORBIDDEN_CHANNEL_KEYS.isdisjoint(citation.keys())

    assert FORBIDDEN_CHANNEL_KEYS.isdisjoint(data.keys())


def test_retrieval_inspect_accepts_candidate_k_override(client: ClientLike) -> None:
    headers = {"Authorization": f"Bearer {_token(client)}"}
    response = client.post(
        "/api/v1/admin/retrieval/inspect",
        json={
            "question": "Which database does RAGAnchor use?",
            "top_k": 2,
            "candidate_k": 11,
            "knowledge_base_id": "default",
        },
        headers=headers,
    )
    assert response.status_code == 200, response.json()
    data = cast(dict[str, Any], response.json())["data"]
    assert data["candidate_k"] == 11
    assert data["top_k"] == 2


def test_public_query_schema_unchanged_by_diagnostics(client: ClientLike) -> None:
    response = client.post(
        "/api/v1/query",
        json={"question": "Which database does RAGAnchor use?"},
    )
    assert response.status_code == 200, response.json()
    data = cast(dict[str, Any], response.json())["data"]
    assert set(data.keys()) == {"answer", "citations", "no_answer"}
    assert "latency_ms" not in data
    assert "candidate_k" not in data
    assert "items" not in data
    assert "retriever_version" not in data
    for citation in data["citations"]:
        assert "revision_id" not in citation
        assert FORBIDDEN_CHANNEL_KEYS.isdisjoint(citation.keys())
