"""API tests for the public query rate-limit hook."""

from __future__ import annotations

from typing import Any, Protocol, cast

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import build_fixture_query_service, create_app
from rag_anchor.config import Settings
from rag_anchor.observability import metrics as obs_metrics
from rag_anchor.rag.readiness import ReadyCheckResult, clear_ready_cache


class ResponseLike(Protocol):
    status_code: int

    def json(self) -> Any: ...


class ClientLike(Protocol):
    def post(
        self,
        url: str,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> ResponseLike: ...

    def get(self, url: str) -> ResponseLike: ...


class _BoomFactory:
    def __call__(self) -> Session:
        raise RuntimeError("connection refused")


def _settings(**overrides: Any) -> Settings:
    base = Settings(
        database_url="postgresql+psycopg://unused",
        query_rate_limit_per_minute=2,
        jobs_sync=True,
        ready_check_ttl_seconds=0,
    )
    if not overrides:
        return base
    data = {field: getattr(base, field) for field in base.__dataclass_fields__}
    data.update(overrides)
    return Settings(**data)


def _client(settings: Settings) -> TestClient:
    return TestClient(
        create_app(
            build_fixture_query_service(),
            settings=settings,
            session_factory=cast(sessionmaker[Session], _BoomFactory()),
        )
    )


def test_query_rate_limit_returns_429() -> None:
    obs_metrics.reset_metrics()
    client = cast(ClientLike, _client(_settings(query_rate_limit_per_minute=2)))
    body = {"question": "what is rag-anchor?"}
    assert client.post("/api/v1/query", json=body).status_code == 200
    assert client.post("/api/v1/query", json=body).status_code == 200
    limited = client.post("/api/v1/query", json=body)
    assert limited.status_code == 429
    payload = limited.json()
    assert payload["code"] == 42901
    assert payload["msg"] == "query_rate_limited"
    assert obs_metrics.snapshot().get("query_rate_limited", 0) >= 1


def test_query_rate_limit_disabled_when_zero() -> None:
    client = cast(ClientLike, _client(_settings(query_rate_limit_per_minute=0)))
    body = {"question": "what is rag-anchor?"}
    for _ in range(5):
        assert client.post("/api/v1/query", json=body).status_code == 200


def test_ready_ok_still_parses_with_optional_extras(monkeypatch: Any) -> None:
    clear_ready_cache()

    def fake_check(
        session_factory: Any,
        *,
        settings: Settings | None = None,
        use_cache: bool = True,
    ) -> ReadyCheckResult:
        del session_factory, settings, use_cache
        return ReadyCheckResult(
            http_status=200,
            code=10000,
            msg="success",
            status="ok",
        )

    def fake_extras(
        session_factory: Any, settings: Settings
    ) -> tuple[str | None, dict[str, Any] | None]:
        del session_factory, settings
        return "no_workers", {"database": "ok", "worker_count": 0}

    monkeypatch.setattr("rag_anchor.app.check_readiness", fake_check)
    monkeypatch.setattr("rag_anchor.app._ready_extras", fake_extras)
    client = cast(ClientLike, _client(_settings(query_rate_limit_per_minute=0)))
    response = client.get("/ready")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == "ok"
    assert data["worker_status"] == "no_workers"
    assert data["dependencies"]["worker_count"] == 0
    # Legacy clients only need status; extras remain optional.
    assert "status" in data
