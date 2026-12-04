"""API tests for admin ops status."""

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


def test_ops_status_requires_auth(client: ClientLike) -> None:
    response = client.get("/api/v1/admin/ops/status")
    assert response.status_code == 401
    assert response.json()["code"] == 40101


def test_ops_status_returns_summary_when_authenticated(client: ClientLike) -> None:
    username = f"ops-{uuid4().hex[:8]}"
    password = "local-ops-pass-1"
    boot = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": username, "password": password},
    )
    assert boot.status_code == 200, boot.json()
    token = boot.json()["data"]["token"]
    response = client.get(
        "/api/v1/admin/ops/status",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200, response.json()
    payload = response.json()
    assert payload["code"] == 10000
    data = payload["data"]
    assert data["db_ok"] is True
    assert "ready" in data
    assert data["ready"]["status"] in {"ok", "degraded", "not_ready"}
    assert isinstance(data["ready"]["code"], int)
    assert isinstance(data["ready"]["msg"], str)
    assert isinstance(data["ready"]["http_status"], int)
    assert isinstance(data["workers"], list)
    assert isinstance(data["recent_jobs"], list)
    assert isinstance(data["recent_sync_runs"], list)
    assert "generated_at" in data


def test_ops_detects_missing_evaluation_worker_with_ordinary_worker_online(
    client: ClientLike, db_session: Session
) -> None:
    from datetime import UTC, datetime, timedelta

    from rag_anchor.db.models import Job, WorkerHeartbeat

    now = datetime.now(UTC)
    db_session.add(WorkerHeartbeat(worker_id="general", updated_at=now))
    db_session.add(
        WorkerHeartbeat(
            worker_id="judge",
            updated_at=now - timedelta(minutes=10),
            meta_json={"role": "evaluation"},
        )
    )
    db_session.add_all(
        [
            Job(
                id="due-evaluation",
                kind="evaluate_dataset",
                status="pending",
                knowledge_base_id="default",
                created_at=now - timedelta(seconds=80),
            ),
            Job(
                id="scheduled-evaluation",
                kind="score_evaluation",
                status="pending",
                knowledge_base_id="default",
                created_at=now - timedelta(minutes=2),
                run_after=now + timedelta(minutes=5),
            ),
            Job(
                id="failed-index",
                kind="reindex_knowledge_base",
                status="failed",
                knowledge_base_id="default",
                finished_at=now - timedelta(minutes=1),
            ),
        ]
    )
    db_session.commit()
    boot = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "ops-fixture", "password": "local-ops-pass-1"},
    )
    response = client.get(
        "/api/v1/admin/ops/status",
        headers={"Authorization": "Bearer " + boot.json()["data"]["token"]},
    )
    assert response.status_code == 200, response.json()
    queues = response.json()["data"]["queues"]
    assert queues["ordinary"]["available_workers"] == 1
    assert queues["ordinary"]["failed_last_24h"] == 1
    evaluation = queues["evaluation"]
    assert evaluation["available_workers"] == 0
    assert evaluation["queued"] == 1
    assert evaluation["scheduled"] == 1
    assert 80 <= evaluation["oldest_wait_seconds"] < 120
    assert evaluation["alerts"] == ["worker_unavailable", "queue_wait"]
    ready = client.get("/ready").json()["data"]
    assert ready["worker_status"] == "ok"
    assert ready["worker_roles"]["evaluation"]["available_workers"] == 0


def test_ops_flags_scoring_work_with_only_a_retrieval_worker(
    client: ClientLike, db_session: Session
) -> None:
    from datetime import UTC, datetime

    from rag_anchor.db.models import Job, WorkerHeartbeat
    from rag_anchor.jobs.evaluation import (
        EVALUATION_PROTOCOL,
        SCORING_CONFIG_FIELD,
        evaluation_config_key,
    )

    now = datetime.now(UTC)
    scoring_key = "fixture-judge-config"
    worker = WorkerHeartbeat(
        worker_id="retrieval-only",
        updated_at=now,
        meta_json={
            "role": "evaluation",
            "evaluation_protocol": EVALUATION_PROTOCOL,
            "evaluation_config": evaluation_config_key(get_settings()),
        },
    )
    db_session.add_all(
        [
            worker,
            Job(
                id="waiting-score",
                kind="score_evaluation",
                status="pending",
                knowledge_base_id="default",
                payload_json={
                    "evaluation_protocol": EVALUATION_PROTOCOL,
                    SCORING_CONFIG_FIELD: scoring_key,
                },
            ),
        ]
    )
    db_session.commit()
    boot = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "ops-fixture", "password": "local-ops-pass-1"},
    )
    headers = {"Authorization": "Bearer " + boot.json()["data"]["token"]}
    first = client.get("/api/v1/admin/ops/status", headers=headers).json()["data"]
    evaluation = first["queues"]["evaluation"]
    assert evaluation["available_workers"] == 1
    assert evaluation["blocked"] == 1
    assert evaluation["oldest_claimable_wait_seconds"] is None
    assert "worker_unavailable" in evaluation["alerts"]

    worker.meta_json = {**(worker.meta_json or {}), SCORING_CONFIG_FIELD: scoring_key}
    db_session.commit()
    recovered = client.get("/api/v1/admin/ops/status", headers=headers).json()["data"]
    assert recovered["queues"]["evaluation"]["blocked"] == 0
    assert (
        recovered["queues"]["evaluation"]["oldest_claimable_wait_seconds"] is not None
    )
    assert recovered["queues"]["evaluation"]["alerts"] == []
