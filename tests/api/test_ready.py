"""Unit-level /ready behavior with injected session factories."""

from __future__ import annotations

from typing import Any, Protocol, cast

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import build_fixture_query_service, create_app
from rag_anchor.config import Settings
from rag_anchor.rag.readiness import ReadyCheckResult, clear_ready_cache


class ResponseLike(Protocol):
    status_code: int

    def json(self) -> Any: ...


class ClientLike(Protocol):
    def get(self, url: str) -> ResponseLike: ...


class _BoomFactory:
    def __call__(self) -> Session:
        raise RuntimeError("connection refused")


def test_ready_maps_database_failure_to_50301(monkeypatch: Any) -> None:
    clear_ready_cache()
    settings = Settings(
        database_url="postgresql+psycopg://unused",
        ready_check_ttl_seconds=0,
    )

    def fake_check(
        session_factory: Any,
        *,
        settings: Settings | None = None,
        use_cache: bool = True,
    ) -> ReadyCheckResult:
        del session_factory, settings, use_cache
        return ReadyCheckResult(
            http_status=503,
            code=50301,
            msg="database_unavailable",
            status="degraded",
        )

    monkeypatch.setattr("rag_anchor.app.check_readiness", fake_check)
    client = cast(
        ClientLike,
        TestClient(
            create_app(
                build_fixture_query_service(),
                settings=settings,
                session_factory=cast(sessionmaker[Session], _BoomFactory()),
            )
        ),
    )
    response = client.get("/ready")
    assert response.status_code == 503
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] == 50301
    assert payload["data"]["status"] == "degraded"


def test_ready_maps_missing_active_index_to_503_with_40901(monkeypatch: Any) -> None:
    clear_ready_cache()
    settings = Settings(
        database_url="postgresql+psycopg://unused",
        ready_check_ttl_seconds=0,
    )

    def fake_check(
        session_factory: Any,
        *,
        settings: Settings | None = None,
        use_cache: bool = True,
    ) -> ReadyCheckResult:
        del session_factory, settings, use_cache
        return ReadyCheckResult(
            http_status=503,
            code=40901,
            msg="index_not_ready",
            status="not_ready",
        )

    monkeypatch.setattr("rag_anchor.app.check_readiness", fake_check)
    client = cast(
        ClientLike,
        TestClient(
            create_app(
                build_fixture_query_service(),
                settings=settings,
                session_factory=cast(sessionmaker[Session], _BoomFactory()),
            )
        ),
    )
    response = client.get("/ready")
    assert response.status_code == 503
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] == 40901
    assert payload["data"]["status"] == "not_ready"


def test_ready_ok_returns_10000(monkeypatch: Any) -> None:
    clear_ready_cache()
    settings = Settings(
        database_url="postgresql+psycopg://unused",
        ready_check_ttl_seconds=0,
    )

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

    monkeypatch.setattr("rag_anchor.app.check_readiness", fake_check)
    client = cast(
        ClientLike,
        TestClient(
            create_app(
                build_fixture_query_service(),
                settings=settings,
                session_factory=cast(sessionmaker[Session], _BoomFactory()),
            )
        ),
    )
    response = client.get("/ready")
    assert response.status_code == 200
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] == 10000
    assert payload["data"]["status"] == "ok"


def test_ready_stale_worker_still_http_200(monkeypatch: Any) -> None:
    """Stale Worker extras must not flip healthy query readiness to 503."""

    clear_ready_cache()
    settings = Settings(
        database_url="postgresql+psycopg://unused",
        ready_check_ttl_seconds=0,
        worker_heartbeat_stale_seconds=30,
    )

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
        session_factory: Any,
        settings: Settings,
    ) -> tuple[str | None, dict[str, Any] | None]:
        del session_factory, settings
        return "stale", {
            "database": "ok",
            "worker_count": 1,
            "fresh_worker_count": 0,
        }

    monkeypatch.setattr("rag_anchor.app.check_readiness", fake_check)
    monkeypatch.setattr("rag_anchor.app._ready_extras", fake_extras)
    client = cast(
        ClientLike,
        TestClient(
            create_app(
                build_fixture_query_service(),
                settings=settings,
                session_factory=cast(sessionmaker[Session], _BoomFactory()),
            )
        ),
    )
    response = client.get("/ready")
    assert response.status_code == 200
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] == 10000
    assert payload["data"]["status"] == "ok"
    assert payload["data"]["worker_status"] == "stale"
    assert payload["data"]["dependencies"]["fresh_worker_count"] == 0
