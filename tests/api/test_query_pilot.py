"""An administrator can enable only an approved, current single-library trial."""

from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import create_app
from rag_anchor.config import Settings
from rag_anchor.db.models import IndexVersion, KnowledgeBase, QueryPilotSettings
from rag_anchor.rag.automatic_pilot import AutomaticPilot
from rag_anchor.rag.automatic_pilot_report import Approval, GateReport, Holdout
from rag_anchor.rag.automatic_subqueries import AutomaticSubqueryPlanner, SubqueryPlan
from rag_anchor.rag.db_retrieval import PgHybridRetriever
from rag_anchor.rag.retrieval_models import RetrievalRequest, RetrievalResult

PATH = "/api/v1/admin/knowledge-bases/default/query-pilot"


def test_hybrid_ranking_change_invalidates_pilot_policy_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(database_url="postgresql+psycopg://unused")
    original = AutomaticPilot.configuration_key(settings, "default")
    monkeypatch.setattr(
        "rag_anchor.rag.automatic_pilot.HYBRID_RETRIEVER_VERSION",
        "different-synthetic-ranking-version",
        raising=False,
    )
    assert AutomaticPilot.configuration_key(settings, "default") != original


def test_pilot_is_closed_with_missing_or_changed_report(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "gate.json"
    settings = replace(
        migrated_database,
        embedding_provider="openai",
        embedding_model_key="fixture-embedding",
        embedding_version="fixture-embed-v1",
        embedding_dimensions=8,
        embedding_endpoint="https://example.invalid/embeddings",
        embedding_token="test",
        answer_provider="openai",
        answer_model_key="fixture-answer",
        answer_version="fixture-answer-v1",
        answer_endpoint="https://example.invalid/responses",
        answer_token="test",
        query_auto_split_kb_ids=frozenset({"default"}),
        query_auto_split_report=str(path),
    )
    db_session.add(
        IndexVersion(
            id="approved-index",
            knowledge_base_id="default",
            embedding_version=settings.embedding_version,
            model_key=settings.embedding_model_key,
            chunk_config_hash=settings.chunk_config().stable_hash(),
            status="active",
        )
    )
    db_session.flush()
    library = db_session.get_one(KnowledgeBase, "default")
    library.active_index_version_id = "approved-index"
    db_session.commit()
    approval = Approval(
        knowledge_base_id="default",
        policy_digest=AutomaticPilot.configuration_key(settings, "default"),
        report_id="isolated-report",
        index_id="approved-index",
        status="passed",
    )
    settings = replace(settings, query_auto_split_approval=approval.model_dump_json())
    closed = TestClient(create_app(settings=settings, session_factory=session_factory))
    login = closed.post(
        "/api/v1/auth/bootstrap",
        json={
            "username": "pilot-fixture",
            "password": "only-an-isolated-test",
        },
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['data']['token']}"}
    enabled = {"enabled": True, "expected_epoch": 0}
    bad = closed.put(PATH, headers=headers, json=enabled)
    assert bad.status_code == 409
    assert bad.json()["data"]["reason"] == "pilot_gate_required"

    holdout = Holdout(
        knowledge_base_id="default",
        index_id="approved-index",
        dataset_digest="1" * 64,
        paired=16,
        double_questions=6,
        single_questions=4,
        partial_questions=3,
        unanswerable_questions=3,
        baseline_complete=4,
        candidate_complete=5,
        baseline_direct_citations=4,
        candidate_direct_citations=5,
        baseline_complete_with_citations=4,
        candidate_complete_with_citations=5,
        candidate_partials_correct=3,
        candidate_refusals_correct=3,
        candidate_false_splits=0,
        candidate_invalid_citations=0,
    )
    gate = GateReport(
        approval=approval,
        regression_cases=30,
        regression_fixed_replay_passed=True,
        regression_automatic_passed=True,
        regression_dataset_digest="2" * 64,
        holdouts=(
            holdout,
            holdout.model_copy(
                update={"knowledge_base_id": "other", "index_id": "other-index"}
            ),
        ),
        warmups_each=5,
        baseline_p95_ms=3500,
        candidate_p95_ms=4600,
    )
    invalid = gate.model_copy(update={"candidate_p95_ms": 7000})
    path.write_text(invalid.model_dump_json())
    slow = TestClient(create_app(settings=settings, session_factory=session_factory))
    assert slow.put(PATH, headers=headers, json=enabled).status_code == 409
    path.write_text(gate.model_dump_json())
    app_one = TestClient(create_app(settings=settings, session_factory=session_factory))
    app_two = TestClient(create_app(settings=settings, session_factory=session_factory))
    ready = app_one.get(PATH, headers=headers).json()["data"]
    assert not ready["enabled"]
    assert ready["eligible"]
    yes = app_one.put(PATH, headers=headers, json=enabled)
    assert yes.status_code == 200, yes.text
    assert yes.json()["data"]["epoch"] == 1
    assert app_two.get(PATH, headers=headers).json()["data"]["enabled"]
    bad_epoch = app_two.put(PATH, headers=headers, json=enabled)
    assert bad_epoch.status_code == 409
    assert bad_epoch.json()["data"]["reason"] == "pilot_epoch_changed"

    planned = 0

    def stop_during_plan(
        _self: AutomaticSubqueryPlanner, _question: str
    ) -> SubqueryPlan:
        nonlocal planned
        planned += 1
        with session_factory.begin() as session:
            row = session.get_one(QueryPilotSettings, "default")
            row.enabled = False
            row.epoch += 1
        return SubqueryPlan("direct", latency_ms=1)

    monkeypatch.setattr(AutomaticSubqueryPlanner, "plan", stop_during_plan)
    selection: list[bool] = []

    def empty_index(
        _self: PgHybridRetriever, request: RetrievalRequest
    ) -> RetrievalResult:
        selection.append(request.automatic_retrieval is not None)
        return RetrievalResult((), "fixture-hybrid", 0, True, index_id="approved-index")

    monkeypatch.setattr(PgHybridRetriever, "retrieve", empty_index)
    request = {
        "question": "发布完成后旧版本是否还在运行，原来的配置应去哪里查询？",
        "top_k": 5,
    }
    public = app_one.post("/api/v1/query", json=request)
    assert public.status_code == 200 and planned == 0
    asked = app_one.post("/api/v1/admin/query", json=request, headers=headers)
    assert asked.status_code == 200, asked.text
    assert asked.json()["data"]["no_answer"] is True
    assert planned == 1
    assert selection == [False, True, False]
    assert "rag-planning" in asked.headers["Server-Timing"]
    assert not app_two.get(PATH, headers=headers).json()["data"]["enabled"]
    enabled_again = app_one.put(
        PATH, headers=headers, json={"enabled": True, "expected_epoch": 2}
    )
    assert enabled_again.status_code == 200
    path.write_text(
        gate.model_copy(
            update={
                "approval": approval.model_copy(update={"report_id": "changed-report"})
            }
        ).model_dump_json()
    )
    assert not app_two.get(PATH, headers=headers).json()["data"]["enabled"]
    stopped = app_two.put(
        PATH, headers=headers, json={"enabled": False, "expected_epoch": 3}
    )
    assert stopped.status_code == 200, stopped.text
    path.write_text(gate.model_dump_json())
    assert not app_one.get(PATH, headers=headers).json()["data"]["enabled"]
