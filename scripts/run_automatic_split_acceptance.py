"""Pair the real administrator query route on frozen local test corpora.

Supply a frozen fixture with two distinct knowledge bases and 16 labeled
questions per library. The JSONL output is for review inside the same
authorized evaluation workspace. It is not itself an approval report.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import create_app
from rag_anchor.config import Settings, get_settings
from rag_anchor.db.session import create_engine, create_session_factory
from rag_anchor.evaluation.datasets import EvaluationAccess
from rag_anchor.evaluation.snapshot import published_corpus
from rag_anchor.fingerprints import canonical_digest
from rag_anchor.rag.automatic_pilot import AutomaticPilot, PilotStatus
from rag_anchor.rag.automatic_pilot_report import Approval
from rag_anchor.rag.automatic_subqueries import AUTOMATIC_SUBQUERY_VERSION


class HoldoutCase(BaseModel):
    id: str = Field(min_length=1)
    question: str = Field(min_length=1, max_length=2000)


class PilotFixture(BaseModel):
    kb_id: str = Field(min_length=1)
    index_id: str = Field(min_length=1)
    corpus_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    cases: list[HoldoutCase] = Field(min_length=16, max_length=16)
    warmup: HoldoutCase


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument(
        "--isolated-db",
        required=True,
        help="Exact name of the already prepared test database",
    )
    parser.add_argument("--kubernetes-kb", default="")
    args = parser.parse_args()
    settings = get_settings()
    target = make_url(settings.database_url)
    if (
        target.host not in {"127.0.0.1", "::1", "localhost"}
        or target.database != args.isolated_db
        or not args.isolated_db.startswith("rag_anchor_acceptance_")
    ):
        parser.error("Use a prepared loopback database named rag_anchor_acceptance_*")
    if settings.embedding_provider != "openai" or settings.answer_provider != "openai":
        parser.error("The paired acceptance runner requires configured real providers")
    username = os.environ.get("RAG_ANCHOR_ACCEPTANCE_ADMIN_USERNAME")
    password = os.environ.get("RAG_ANCHOR_ACCEPTANCE_ADMIN_PASSWORD")
    if not username or not password:
        parser.error("Set the credentials for the isolated acceptance administrator")
    try:
        raw = json.loads(args.fixture.read_text())
        fixtures = tuple(PilotFixture.model_validate(item) for item in raw)
    except (OSError, ValueError, TypeError, ValidationError):
        parser.error("Invalid frozen two-library fixture")
    if len(fixtures) != 2 or len({fixture.kb_id for fixture in fixtures}) != 2:
        parser.error("Exactly two distinct holdout libraries are required")
    if any(
        len({case.id for case in fixture.cases}) != len(fixture.cases)
        or fixture.warmup.id in {case.id for case in fixture.cases}
        for fixture in fixtures
    ):
        parser.error("Keep holdout IDs unique and warmup separate")

    engine = create_engine(settings)
    factory = create_session_factory(engine=engine, settings=settings)
    access = EvaluationAccess(factory, settings)
    try:
        for fixture in fixtures:
            _pair(
                fixture,
                settings,
                factory,
                access,
                username,
                password,
                args.kubernetes_kb,
            )
    finally:
        engine.dispose()


def _pair(
    fixture: PilotFixture,
    settings: Settings,
    factory: sessionmaker[Session],
    access: EvaluationAccess,
    username: str,
    password: str,
    kubernetes_kb: str,
) -> None:

    def check_corpus() -> None:
        with factory() as session:
            corpus = published_corpus(session, access, fixture.kb_id)
        if (
            corpus.scope is not None
            or corpus.index_id != fixture.index_id
            or canonical_digest(corpus.model_dump(mode="json")) != fixture.corpus_digest
        ):
            raise RuntimeError("The approved local corpus changed")

    check_corpus()
    configuration = replace(
        settings,
        query_auto_split_kb_ids=frozenset({fixture.kb_id}),
        query_auto_split_kubernetes_kb_ids=frozenset({kubernetes_kb})
        if kubernetes_kb
        else frozenset(),
        query_rate_limit_per_minute=160,
        query_feedback_enabled=False,
    )
    digest = AutomaticPilot.configuration_key(configuration, fixture.kb_id)
    marker = Approval(
        knowledge_base_id=fixture.kb_id,
        index_id=fixture.index_id,
        policy_digest=digest,
        report_id="isolated-http-acceptance",
        status="passed",
    )
    candidate = False

    def status(*_: object) -> PilotStatus:
        return PilotStatus(
            enabled=candidate,
            configured_enabled=candidate,
            eligible=True,
            epoch=1,
            stage_version=AUTOMATIC_SUBQUERY_VERSION,
            report_id=marker.report_id,
            policy_digest=digest,
        )

    with (
        patch.object(AutomaticPilot, "_approval", return_value=marker),
        patch.object(AutomaticPilot, "status", side_effect=status),
        TestClient(
            create_app(settings=configuration, session_factory=factory)
        ) as client,
    ):
        login = client.post(
            "/api/v1/auth/login",
            json={"username": username, "password": password},
        )
        login.raise_for_status()
        client.headers["Authorization"] = "Bearer " + login.json()["data"]["token"]
        try:
            for position, case in enumerate([fixture.warmup] * 5 + fixture.cases):
                for variant in (
                    ("baseline", "candidate")
                    if position % 2 == 0
                    else ("candidate", "baseline")
                ):
                    candidate = variant == "candidate"
                    check_corpus()
                    started = perf_counter()
                    response = client.post(
                        "/api/v1/admin/query",
                        json={
                            "knowledge_base_id": fixture.kb_id,
                            "question": case.question,
                            "top_k": 5,
                        },
                    )
                    elapsed = (perf_counter() - started) * 1000
                    check_corpus()
                    envelope = response.json()
                    print(
                        json.dumps(
                            {
                                "kb_id": fixture.kb_id,
                                "index_id": fixture.index_id,
                                "case_id": case.id,
                                "variant": variant,
                                "warmup": position < 5,
                                "elapsed_ms": round(elapsed, 3),
                                "status": response.status_code,
                                "trace_id": envelope.get("trace_id"),
                                "answer": envelope.get("data"),
                                "query_count": response.headers.get(
                                    "X-RAG-Anchor-Retrieval-Queries"
                                ),
                                "server_timing": response.headers.get("Server-Timing"),
                                "policy_digest": digest,
                            },
                            ensure_ascii=False,
                        ),
                        flush=True,
                        file=sys.stdout,
                    )
        finally:
            client.post("/api/v1/auth/logout").raise_for_status()


if __name__ == "__main__":
    main()
