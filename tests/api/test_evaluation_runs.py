"""Evaluation scenarios driven through the management API and real Worker."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Literal, cast

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import create_app
from rag_anchor.config import Settings
from rag_anchor.embeddings.indexing import DefaultIndexingService

EVALUATION = "/api/v1/admin/evaluation"


@pytest.fixture
def console(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> tuple[httpx.Client, dict[str, str]]:
    db_session.commit()
    client = cast(
        httpx.Client,
        TestClient(
            create_app(settings=migrated_database, session_factory=session_factory)
        ),
    )
    result = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "eval_admin", "password": "synthetic-evaluation-passphrase"},
    )
    assert result.status_code == 200
    return client, {"Authorization": "Bearer " + result.json()["data"]["token"]}


def add_dataset(
    client: httpx.Client,
    headers: dict[str, str],
    *cases: str,
    extra_headers: str = "",
) -> dict[str, Any]:
    columns = (
        "case_id,question,ground_truth,expected_document,"
        "evidence_anchor,expected_no_answer"
    )
    body = ("\n".join((columns + extra_headers, *cases)) + "\n").encode()
    response = client.post(
        EVALUATION + "/datasets",
        headers=headers,
        data={"source_knowledge_base_id": "default", "name": "Synthetic evaluation"},
        files={"file": ("questions.csv", body, "text/csv")},
    )
    assert response.status_code == 201, response.json()
    return response.json()["data"]


def evaluation_input(dataset: dict[str, Any]) -> dict[str, object]:
    return {
        "dataset_id": dataset["id"],
        "dataset_version_id": dataset["latest_version"]["id"],
        "knowledge_base_id": "default",
    }


def test_evaluation_preflight_distinguishes_unpublished_and_empty_index(
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    migrated_database: Settings,
) -> None:
    client, headers = console
    dataset = add_dataset(client, headers, "Q1,Who manages the night shift?,,,,是")
    request = evaluation_input(dataset)
    assert client.post(EVALUATION + "/preflight", json=request).status_code == 401
    unpublished = client.post(EVALUATION + "/preflight", json=request, headers=headers)
    assert unpublished.status_code == 409, unpublished.json()
    assert unpublished.json()["data"]["reason"] == "evaluation_index_unpublished"
    DefaultIndexingService.create(db_session, settings=migrated_database).build_index(
        "default"
    )
    db_session.commit()
    ready = client.post(EVALUATION + "/preflight", json=request, headers=headers)
    assert ready.status_code == 200, ready.json()
    data = ready.json()["data"]
    assert data["case_count"] == 1
    assert data["document_count"] == 0
    assert data["top_k"] == 5 and data["candidate_k"] == 20
    assert len(data["preflight_digest"]) == 64


@pytest.mark.parametrize(
    ("copies", "reason"),
    [
        (0, "evaluation_target_document_missing"),
        (2, "evaluation_target_document_ambiguous"),
    ],
)
def test_evaluation_preflight_identifies_unresolved_question(
    copies: int,
    reason: str,
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    migrated_database: Settings,
) -> None:
    client, headers = console
    published_document(client, headers, db_session, migrated_database)
    dataset = add_dataset(
        client,
        headers,
        "Q01,How long are snapshots retained?,14 days,Synthetic handbook,"
        "Nightly snapshots last 14 days.,否",
    )
    target = client.post(
        "/api/v1/admin/knowledge-bases",
        json={"name": "Target for preflight"},
        headers=headers,
    )
    assert target.status_code in {200, 201}, target.json()
    library = target.json()["data"]["id"]
    if copies:
        documents = {
            published_document(
                client, headers, db_session, migrated_database, library=library
            )
            for _ in range(copies)
        }
        assert len(documents) == copies
    else:
        DefaultIndexingService.create(
            db_session, settings=migrated_database
        ).build_index(library)
        db_session.commit()

    response = client.post(
        EVALUATION + "/preflight",
        json={**evaluation_input(dataset), "knowledge_base_id": library},
        headers=headers,
    )
    assert response.status_code == 409, response.json()
    problem = response.json()["data"]
    assert problem["reason"] == "evaluation_expected_document_unresolved"
    assert [(issue["loc"], issue["type"]) for issue in problem["errors"]] == [
        (["body", "case_id", "Q01"], reason),
    ]


def test_evaluation_submit_is_idempotent_and_empty_index_skips_answer(
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from rag_anchor.jobs.worker import JobWorker

    client, headers = console
    dataset = add_dataset(client, headers, "Q1,Who manages the night shift?,,,,是")
    DefaultIndexingService.create(db_session, settings=migrated_database).build_index(
        "default"
    )
    db_session.commit()
    inputs = evaluation_input(dataset)
    preflight = client.post(EVALUATION + "/preflight", json=inputs, headers=headers)
    assert preflight.status_code == 200, preflight.json()
    submitted = {
        **inputs,
        "preflight_digest": preflight.json()["data"]["preflight_digest"],
        "submission_key": "browser-retry",
    }
    disabled = client.post(EVALUATION + "/runs", json=submitted, headers=headers)
    assert disabled.status_code == 409, disabled.json()
    assert disabled.json()["data"]["reason"] == "evaluation_submissions_disabled"

    settings = replace(migrated_database, evaluation_enabled=True)
    client = cast(
        httpx.Client,
        TestClient(create_app(settings=settings, session_factory=session_factory)),
    )
    unavailable = client.post(EVALUATION + "/runs", json=submitted, headers=headers)
    assert unavailable.status_code == 503, unavailable.json()
    assert unavailable.json()["data"]["reason"] == "evaluation_worker_unavailable"
    ordinary = JobWorker(session_factory, settings, "regular")
    worker = JobWorker(session_factory, settings, "evaluation", role="evaluation")
    assert not worker.run_once()

    def submit() -> httpx.Response:
        return client.post(EVALUATION + "/runs", json=submitted, headers=headers)

    with ThreadPoolExecutor(max_workers=2) as executor:
        requests = [executor.submit(submit) for _ in range(2)]
        responses = [request.result(timeout=10) for request in requests]
    for response in responses:
        assert response.status_code == 202, response.json()
    first, second = (response.json()["data"] for response in responses)
    assert first == second
    conflict = client.post(
        EVALUATION + "/runs", json={**submitted, "top_k": 1}, headers=headers
    )
    assert conflict.status_code == 409
    assert conflict.json()["data"]["reason"] == "evaluation_submission_conflict"

    run = EVALUATION + "/runs/" + first["run_id"]
    assert client.get(run, headers=headers).json()["data"]["status"] == "pending"
    assert not ordinary.run_once()
    assert worker.run_once()
    assert client.get(run, headers=headers).json()["data"]["status"] == "succeeded"
    items = client.get(run + "/cases", headers=headers).json()["data"]["items"]
    assert len(items) == 1
    assert items[0]["retrieval_status"] == "succeeded"
    assert items[0]["generation_status"] == "skipped"
    assert items[0]["no_answer"] is True
    assert items[0]["hits"] == []
    assert items[0]["citation_chunk_ids"] == []

    cancelled = start_evaluation(client, headers, dataset, "cancel-queued")
    cancelled_job = cancelled["job_id"]
    response = client.post(
        f"/api/v1/admin/jobs/{cancelled_job}/cancel", headers=headers
    )
    assert response.status_code == 200, response.json()
    cancelled_run = cancelled["run_id"]
    assert (
        client.get(EVALUATION + f"/runs/{cancelled_run}", headers=headers).json()[
            "data"
        ]["terminal_reason"]
        == "cancelled"
    )

    DefaultIndexingService.create(db_session, settings=settings).build_index("default")
    db_session.commit()
    closed = cast(
        httpx.Client,
        TestClient(
            create_app(
                settings=replace(settings, evaluation_enabled=False),
                session_factory=session_factory,
            )
        ),
    )
    replay = closed.post(EVALUATION + "/runs", json=submitted, headers=headers)
    assert replay.status_code == 202, replay.json()
    assert replay.json()["data"] == first


def published_document(
    client: httpx.Client,
    headers: dict[str, str],
    db_session: Session,
    settings: Settings,
    *,
    library: str = "default",
    title: str = "Synthetic handbook",
    marker: str = "Nightly snapshots last 14 days.",
) -> str:
    previews = "/api/v1/admin/document-previews"
    response = client.post(
        previews,
        headers=headers,
        data={"knowledge_base_id": library},
        files={
            "file": (
                "handbook.md",
                f"# {title}\n\n{marker}\n".encode(),
                "text/markdown",
            )
        },
    )
    assert response.status_code == 200, response.json()
    preview = response.json()["data"]
    committed = client.post(
        f"{previews}/{preview['preview_id']}/commit",
        headers=headers,
        json={
            "title": title,
            "content_hash": preview["content_hash"],
            "chunk_config_hash": preview["chunk_config_hash"],
        },
    )
    assert committed.status_code == 200, committed.json()
    DefaultIndexingService.create(db_session, settings=settings).build_index(library)
    db_session.commit()
    return cast(str, committed.json()["data"]["document_id"])


def start_evaluation(
    client: httpx.Client,
    headers: dict[str, str],
    dataset: dict[str, Any],
    key: str,
    *,
    library: str = "default",
    top_k: int = 5,
    strategy: str | None = None,
) -> dict[str, Any]:
    params = {**evaluation_input(dataset), "knowledge_base_id": library, "top_k": top_k}
    if strategy is not None:
        params["retrieval_strategy"] = strategy
    preflight = client.post(EVALUATION + "/preflight", json=params, headers=headers)
    assert preflight.status_code == 200, preflight.json()
    response = client.post(
        EVALUATION + "/runs",
        headers=headers,
        json={
            **params,
            "preflight_digest": preflight.json()["data"]["preflight_digest"],
            "submission_key": key,
        },
    )
    assert response.status_code == 202, response.json()
    return response.json()["data"]


@pytest.mark.parametrize("cancel", [False, True], ids=["reclaim", "cancel"])
def test_evaluation_run_does_not_repeat_started_stage(
    cancel: bool,
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime, timedelta
    from threading import Event

    from sqlalchemy import update

    from rag_anchor.db.models import Job
    from rag_anchor.generation.fake import FakeAnswerGenerator
    from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer
    from rag_anchor.jobs.worker import JobWorker

    original, headers = console
    settings = replace(migrated_database, evaluation_enabled=True)
    published_document(original, headers, db_session, settings)
    first_question = "How long do nightly snapshots last?"
    second_question = "When do nightly snapshots expire?"
    cases = [
        f"Q1,{first_question},14 days,Synthetic handbook,"
        "Nightly snapshots last 14 days.,否"
    ]
    if not cancel:
        cases.append(
            f"Q2,{second_question},14 days,Synthetic handbook,"
            "Nightly snapshots last 14 days.,否"
        )
    dataset = add_dataset(original, headers, *cases)
    client = cast(
        httpx.Client,
        TestClient(
            create_app(
                settings=settings,
                session_factory=session_factory,
            )
        ),
    )
    worker = JobWorker(
        session_factory, settings, "reused-worker", role="evaluation", lease_seconds=300
    )
    assert not worker.run_once()
    receipt = start_evaluation(client, headers, dataset, "first-run")
    run = EVALUATION + "/runs/" + receipt["run_id"]
    job_id = cast(str, receipt["job_id"])
    started, release = Event(), Event()
    replacement_started, release_replacement = Event(), Event()
    calls: list[str] = []
    generate = FakeAnswerGenerator.generate

    def paused_answer(
        model: FakeAnswerGenerator, request: AnswerRequest
    ) -> GeneratedAnswer:
        calls.append(request.question)
        if request.question == first_question:
            started.set()
            assert release.wait(10)
        else:
            replacement_started.set()
            assert release_replacement.wait(10)
        return generate(model, request)

    monkeypatch.setattr(FakeAnswerGenerator, "generate", paused_answer)
    with ThreadPoolExecutor(max_workers=2) as pool:
        previous = pool.submit(worker.run_once)
        try:
            assert started.wait(5)
            current = client.get(run + "/cases", headers=headers).json()["data"][
                "items"
            ][0]
            assert current["retrieval_status"] == "succeeded"
            assert current["generation_status"] == "started"
            assert current["evidence_rank"] == 1
            ops = client.get("/api/v1/admin/ops/status", headers=headers).json()["data"]
            assert any(
                row["role"] == "evaluation" and row["busy"] and not row["stale"]
                for row in ops["workers"]
            )
            if cancel:
                created = client.post(
                    "/api/v1/admin/knowledge-bases",
                    headers=headers,
                    json={"name": "Ordinary indexing while evaluating"},
                )
                assert created.status_code in {200, 201}
                library = created.json()["data"]["id"]
                queued = client.post(
                    f"/api/v1/admin/knowledge-bases/{library}/reindex", headers=headers
                )
                assert queued.status_code == 202
                assert JobWorker(
                    session_factory, settings, "unblocked-ordinary"
                ).run_once()
                ordinary_id = queued.json()["data"]["id"]
                ordinary = client.get(
                    f"/api/v1/admin/jobs/{ordinary_id}", headers=headers
                ).json()["data"]
                assert ordinary["status"] == "succeeded"
            if cancel:
                response = client.post(
                    f"/api/v1/admin/jobs/{job_id}/cancel", headers=headers
                )
                assert response.status_code == 200, response.json()
            else:
                replacement = JobWorker(
                    session_factory, settings, "reused-worker", role="evaluation"
                )
                past = datetime.now(UTC) - timedelta(seconds=2)
                with session_factory.begin() as session:
                    session.execute(
                        update(Job)
                        .where(Job.id == job_id)
                        .values(lease_expires_at=past)
                    )
                assert not replacement.run_once()
                with session_factory.begin() as session:
                    session.execute(
                        update(Job).where(Job.id == job_id).values(run_after=past)
                    )
                next_attempt = pool.submit(replacement.run_once)
                assert replacement_started.wait(5)
                release.set()
                assert previous.result(timeout=5)
                while_running = client.get(run, headers=headers).json()["data"]
                assert while_running["status"] == "running"
                release_replacement.set()
                assert next_attempt.result(timeout=5)
        finally:
            release.set()
            release_replacement.set()
        assert previous.result(timeout=5)

    settled = client.get(run, headers=headers).json()["data"]
    assert settled["status"] == ("cancelled" if cancel else "succeeded")
    assert settled["terminal_reason"] == (
        "cancelled" if cancel else "completed_with_errors"
    )
    case = client.get(run + "/cases", headers=headers).json()["data"]["items"][0]
    assert case["generation_status"] == "unknown"
    assert case["answer"] is None and case["citation_chunk_ids"] == []
    assert case["evidence_rank"] == 1
    assert calls == ([first_question] if cancel else [first_question, second_question])


def test_evaluation_preflight_distinguishes_declared_and_observed_embedding(
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    migrated_database: Settings,
) -> None:
    client, headers = console
    published_document(client, headers, db_session, migrated_database)
    dataset = add_dataset(client, headers, "Q1,Who manages the night shift?,,,,是")
    response = client.post(
        EVALUATION + "/preflight", headers=headers, json=evaluation_input(dataset)
    )
    assert response.status_code == 200
    result = response.json()["data"]
    evidence = result["embedding_build_evidence"]
    assert evidence["status"] == "verified"
    assert evidence["batch_count"] == 1
    assert evidence["observed_count"] == 1
    assert evidence["identity"]["source"] == "fake"
    assert result["embedding_model"] == migrated_database.embedding_model_key


@pytest.mark.parametrize(
    "reported, expected",
    [
        (("A", "A", "A"), "verified"),
        (("A", None, "A"), "unverified"),
        (("A", None, "B"), "conflict"),
    ],
)
def test_evaluation_preflight_counts_actual_remote_embedding_batches(
    reported: tuple[str | None, ...],
    expected: str,
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    from rag_anchor.embeddings.remote import build_http_json_embedding_provider
    from rag_anchor.providers.http_json import HttpJsonTransport

    client, headers = console
    for i in range(3):
        published_document(
            client,
            headers,
            db_session,
            migrated_database,
            title=f"Test file {i}",
            marker=f"Synthetic publication record {i}.",
        )
    settings = replace(
        migrated_database,
        embedding_provider="http_json",
        embedding_endpoint="https://models.example.invalid/embed",
        embedding_token="synthetic-test-token",
        embedding_model_key="remote-embed",
        embedding_version="declared-remote",
        embedding_dimensions=8,
        embedding_remote_batch_size=1,
    )
    observations = iter(reported)

    def respond(request: httpx.Request) -> httpx.Response:
        snapshot = next(observations)
        payload: dict[str, object] = {
            "model": "remote-embed",
            "version": "declared-remote",
            "dimensions": 8,
            "data": [{"index": 0, "embedding": [1, 0, 0, 0, 0, 0, 0, 0]}],
        }
        if snapshot is not None:
            payload["model_snapshot"] = snapshot
        return httpx.Response(200, json=payload, request=request)

    with httpx.Client(transport=httpx.MockTransport(respond)) as model:
        transport = HttpJsonTransport(
            endpoint="https://models.example.invalid/embed",
            token="synthetic-test-token",
            connect_timeout_seconds=1,
            read_timeout_seconds=1,
            total_timeout_seconds=2,
            max_retries=0,
            role="embedding",
            client=model,
        )
        provider = build_http_json_embedding_provider(settings, transport=transport)
        index = DefaultIndexingService.create(
            db_session, settings=settings, provider=provider
        ).build_index("default")
        db_session.commit()
    assert index.embedding_count == 3
    dataset = add_dataset(client, headers, "Q1,Who manages the night shift?,,,,是")
    routed = cast(
        httpx.Client,
        TestClient(
            create_app(
                settings=settings,
                session_factory=session_factory,
            )
        ),
    )
    response = routed.post(
        EVALUATION + "/preflight", headers=headers, json=evaluation_input(dataset)
    )
    if expected == "conflict":
        assert response.status_code == 409, response.json()
        assert (
            response.json()["data"]["reason"]
            == "evaluation_embedding_identity_conflict"
        )
    else:
        assert response.status_code == 200, response.json()
        proof = response.json()["data"]["embedding_build_evidence"]
        assert proof["status"] == expected
        assert proof["batch_count"] == 3
        assert proof["observed_count"] == (3 if expected == "verified" else 2)


def test_evaluation_inflight_write_rechecks_document_retirement(
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rag_anchor.generation.fake import FakeAnswerGenerator
    from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer
    from rag_anchor.jobs.worker import JobWorker

    original, headers = console
    settings = replace(migrated_database, evaluation_enabled=True)
    document_id = published_document(original, headers, db_session, settings)
    dataset = add_dataset(
        original,
        headers,
        "Q1,How long do nightly snapshots last?,14 days,Synthetic handbook,"
        "Nightly snapshots last 14 days.,否",
    )
    client = cast(
        httpx.Client,
        TestClient(
            create_app(
                settings=settings,
                session_factory=session_factory,
            )
        ),
    )
    worker = JobWorker(session_factory, settings, "eval-fence", role="evaluation")
    assert not worker.run_once()
    inputs = evaluation_input(dataset)
    checked = client.post(EVALUATION + "/preflight", headers=headers, json=inputs)
    digest = checked.json()["data"]["preflight_digest"]
    DefaultIndexingService.create(db_session, settings=settings).build_index("default")
    db_session.commit()
    stale = client.post(
        EVALUATION + "/runs",
        headers=headers,
        json={
            **inputs,
            "preflight_digest": digest,
            "submission_key": "stale",
        },
    )
    assert stale.status_code == 409
    assert stale.json()["data"]["reason"] == "evaluation_snapshot_changed"

    queued = start_evaluation(client, headers, dataset, "queued")
    DefaultIndexingService.create(db_session, settings=settings).build_index("default")
    db_session.commit()
    assert worker.run_once()
    queued_id = queued["run_id"]
    queued_cases = client.get(
        EVALUATION + f"/runs/{queued_id}/cases", headers=headers
    ).json()["data"]
    assert queued_cases["run"]["status"] == "failed"
    assert queued_cases["items"][0]["retrieval_status"] == "not_run"

    receipt = start_evaluation(client, headers, dataset, "retire-on-generation")
    answer = FakeAnswerGenerator.generate

    def retire_then_answer(
        model: FakeAnswerGenerator, request: AnswerRequest
    ) -> GeneratedAnswer:
        retired = client.post(
            f"/api/v1/admin/documents/{document_id}/deactivate", headers=headers
        )
        assert retired.status_code == 200, retired.json()
        return answer(model, request)

    monkeypatch.setattr(FakeAnswerGenerator, "generate", retire_then_answer)
    assert worker.run_once()
    result = client.get(
        EVALUATION + f"/runs/{receipt['run_id']}/cases", headers=headers
    )
    assert result.status_code == 200, result.json()
    data = result.json()["data"]
    assert data["run"]["status"] == "failed"
    assert data["run"]["terminal_reason"] == "evaluation_snapshot_changed"
    item = data["items"][0]
    assert item["status"] == "restricted"
    assert item["generation_status"] == "unknown"
    assert "answer" not in item


@pytest.mark.parametrize("protocol", ["http_json", "openai"])
@pytest.mark.parametrize(
    "outcome", ["unknown_citation", "missing_citation", "timeout", "no_answer"]
)
def test_evaluation_answer_adapters_keep_citation_issues_separate(
    protocol: Literal["http_json", "openai"],
    outcome: str,
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import json

    from rag_anchor.generation import openai, remote
    from rag_anchor.jobs.worker import JobWorker
    from rag_anchor.providers.http_json import HttpJsonTransport

    original, headers = console
    published_document(original, headers, db_session, migrated_database)
    dataset = add_dataset(original, headers, "Q1,What are the duty numbers?,,,,是")
    settings = replace(
        migrated_database,
        evaluation_enabled=True,
        answer_provider=protocol,
        answer_model_key="synthetic-model",
        answer_version="declared-answer",
        answer_endpoint="https://models.example.invalid/v1/responses",
        answer_token="synthetic-test-token",
    )

    def respond(request: httpx.Request) -> httpx.Response:
        if outcome == "timeout":
            raise httpx.ReadTimeout("synthetic timed out", request=request)
        is_empty = outcome == "no_answer"
        answer: dict[str, object] = {
            "answer": None if is_empty else "A synthetic answer.",
            "no_answer": is_empty,
            "citation_chunk_ids": ["unretrieved"]
            if outcome == "unknown_citation"
            else [],
        }
        if protocol == "openai":
            answer = {
                "status": "completed",
                "model_snapshot": "immutable-snapshot",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {"type": "output_text", "text": json.dumps(answer)}
                        ],
                    }
                ],
            }
        else:
            answer["model_snapshot"] = "immutable-snapshot"
        return httpx.Response(200, json=answer, request=request)

    with httpx.Client(transport=httpx.MockTransport(respond)) as model:
        transport = HttpJsonTransport(
            endpoint="https://models.example.invalid/v1/responses",
            token="synthetic-test-token",
            connect_timeout_seconds=1,
            read_timeout_seconds=1,
            total_timeout_seconds=2,
            max_retries=0,
            role="answer",
            client=model,
        )

        def answer_transport(*_args: object, **_kwargs: object) -> HttpJsonTransport:
            return transport

        monkeypatch.setattr(
            openai if protocol == "openai" else remote,
            "build_answer_transport",
            answer_transport,
        )
        client = cast(
            httpx.Client,
            TestClient(
                create_app(
                    settings=settings,
                    session_factory=session_factory,
                )
            ),
        )
        worker = JobWorker(
            session_factory, settings, "adapter-worker", role="evaluation"
        )
        assert not worker.run_once()
        receipt = start_evaluation(client, headers, dataset, "adapter-run")
        assert worker.run_once()
        result = client.get(
            EVALUATION + f"/runs/{receipt['run_id']}/cases", headers=headers
        )

        public = client.post(
            "/api/v1/query",
            json={
                "question": "How long do nightly snapshots last?",
                "top_k": 1,
            },
        )
        assert public.status_code == (200 if outcome == "no_answer" else 502)

    assert result.status_code == 200, result.json()
    case = result.json()["data"]["items"][0]
    assert case["retrieval_status"] == "succeeded"
    assert case["hits"]
    if outcome == "no_answer":
        assert case["generation_status"] == "succeeded"
        assert case["no_answer"] is True
        assert case["citation_status"] == "not_applicable"
    elif outcome == "timeout":
        assert case["generation_status"] == "failed"
        assert case["citation_status"] == "unavailable"
        assert case["generation_error"] == "answer_timeout"
    else:
        assert case["generation_status"] == "failed"
        assert case["citation_status"] == "failed"
        assert case["generation_error"] == "invalid_citation"
    if outcome != "no_answer":
        records = [
            entry
            for entry in caplog.records
            if entry.message == "evaluation_completed_with_errors"
        ]
        assert len(records) == 1
        fields = vars(records[0])
        assert fields["run_id"] == receipt["run_id"]
        assert fields["stage_error_counts"] == {case["generation_error"]: 1}
        assert fields["citation_count"] == 0
        assert fields["trace_id"]


def test_evaluation_history_hides_revoked_manifest_document(
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rag_anchor.embeddings.fake import FakeEmbeddingProvider
    from rag_anchor.jobs.worker import JobWorker

    original, headers = console
    settings = replace(migrated_database, evaluation_enabled=True)
    title, marker = "Synthetic private handbook", "Private marker 093 synthetic."
    document_id = published_document(
        original, headers, db_session, settings, title=title, marker=marker
    )
    dataset = add_dataset(original, headers, "Q1,zxyvksl,,,,是")

    def no_match(embedding: FakeEmbeddingProvider, _: str) -> list[float]:
        return [0.0] * embedding.dimensions

    monkeypatch.setattr(FakeEmbeddingProvider, "embed_query", no_match)
    client = cast(
        httpx.Client,
        TestClient(
            create_app(
                settings=settings,
                session_factory=session_factory,
            )
        ),
    )
    worker = JobWorker(session_factory, settings, "history-reader", role="evaluation")
    assert not worker.run_once()
    receipt = start_evaluation(client, headers, dataset, "zero-recall")
    assert worker.run_once()
    route = EVALUATION + f"/runs/{receipt['run_id']}/cases"
    before = client.get(route, headers=headers)
    assert before.status_code == 200, before.json()
    assert before.json()["data"]["items"][0]["hits"] == []
    assert before.json()["data"]["run"]["manifest"][0]["title"] == title
    assert before.json()["data"]["run"]["manifest"][0]["document_id"] == document_id

    deleted = client.delete(f"/api/v1/admin/documents/{document_id}", headers=headers)
    assert deleted.status_code == 200, deleted.json()
    after = client.get(route, headers=headers)
    assert after.status_code == 200, after.json()
    assert after.headers["Cache-Control"] == "no-store"
    assert all(value not in after.text for value in (title, document_id, marker))
    assert after.json()["data"]["run"]["manifest"] == []
    assert after.json()["data"]["run"]["manifest_restricted_count"] == 1
    assert after.json()["data"]["items"][0]["no_answer"] is True


def stage_reparse(
    client: httpx.Client, headers: dict[str, str], document_id: str
) -> dict[str, Any]:
    root = "/api/v1/admin"
    changed = client.put(
        f"{root}/knowledge-bases/default/chunk-config",
        headers=headers,
        json={
            "target_tokens": 160,
            "overlap_tokens": 20,
            "min_tokens": 32,
            "max_tokens": 250,
            "strategy": "structure",
        },
    )
    assert changed.status_code == 200, changed.json()
    document_url = f"{root}/documents/{document_id}"
    detail = client.get(document_url, headers=headers).json()["data"]
    candidate = client.post(
        document_url + "/reparse",
        headers=headers,
        json={
            "expected_active_revision_id": detail["document"]["active_revision_id"],
            "expected_chunk_config_hash": changed.json()["data"]["chunk_config_hash"],
        },
    )
    assert candidate.status_code == 200, candidate.json()
    return candidate.json()["data"]


def publish_from_console(
    client: httpx.Client,
    headers: dict[str, str],
    factory: sessionmaker[Session],
    settings: Settings,
    reparse_id: str | None = None,
) -> None:
    from rag_anchor.jobs.worker import JobWorker

    payload = {"reparse_id": reparse_id} if reparse_id else None
    submitted = client.post(
        "/api/v1/admin/knowledge-bases/default/reindex",
        headers=headers,
        json=payload,
    )
    assert submitted.status_code == 202, submitted.json()
    worker = JobWorker(factory, settings, "ordinary-publication")
    assert worker.run_once()
    job = client.get(
        "/api/v1/admin/jobs/" + submitted.json()["data"]["id"], headers=headers
    )
    assert job.json()["data"]["status"] == "succeeded", job.json()


def test_evaluation_evidence_uses_historical_revision_and_whole_case_access(
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Sequence

    from rag_anchor.embeddings.fake import FakeEmbeddingProvider
    from rag_anchor.evaluation.datasets import AccessProof, Annotation, EvaluationAccess
    from rag_anchor.generation.fake import FakeAnswerGenerator
    from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer
    from rag_anchor.jobs.worker import JobWorker

    original, headers = console
    settings = replace(migrated_database, evaluation_enabled=True)

    def uniform(
        model: FakeEmbeddingProvider, texts: Sequence[str]
    ) -> list[list[float]]:
        return [[1.0] + [0.0] * (model.dimensions - 1) for _ in texts]

    monkeypatch.setattr(FakeEmbeddingProvider, "embed_documents", uniform)
    main = published_document(original, headers, db_session, settings)
    second = published_document(
        original,
        headers,
        db_session,
        settings,
        title="Secondary synthetic note",
        marker="Snapshots are written nightly.",
    )
    dataset = add_dataset(
        original,
        headers,
        "Q1,How long do nightly snapshots last?,14 days,Synthetic handbook,"
        "Nightly snapshots last 14 days.,否",
        "Q2,What number handles overnight calls?,,,,是",
    )
    generate = FakeAnswerGenerator.generate

    def answer(model: FakeAnswerGenerator, request: AnswerRequest) -> GeneratedAnswer:
        if request.question.startswith("What number"):
            return GeneratedAnswer(None, (), True, model.generator_version)
        return generate(model, request)

    monkeypatch.setattr(FakeAnswerGenerator, "generate", answer)
    client = cast(
        httpx.Client,
        TestClient(
            create_app(
                settings=settings,
                session_factory=session_factory,
            )
        ),
    )
    worker = JobWorker(session_factory, settings, "history-evidence", role="evaluation")
    assert not worker.run_once()
    started = start_evaluation(client, headers, dataset, "history-evidence")
    assert worker.run_once()
    route = EVALUATION + f"/runs/{started['run_id']}"
    original_result = client.get(route + "/cases", headers=headers)
    assert original_result.status_code == 200, original_result.json()
    annotated, empty = original_result.json()["data"]["items"]
    assert empty["no_answer"] is True and empty["citation_chunk_ids"] == [], (
        empty["retrieval_status"],
        empty["generation_status"],
        empty["generation_error"],
        original_result.json()["data"]["run"]["terminal_reason"],
        original_result.json()["data"]["run"]["status"],
        annotated["retrieval_status"],
        annotated["generation_status"],
    )
    assert annotated["citation_chunk_ids"]
    hit = next(hit for hit in empty["hits"] if hit["document_id"] == main)
    query = {"case_id": "Q2", "chunk_id": hit["chunk_id"]}
    saved = client.get(route + "/evidence", params=query, headers=headers)
    assert saved.status_code == 200, saved.json()
    assert saved.json()["data"]["revision_id"] == hit["revision_id"]
    assert saved.json()["data"]["cited"] is False
    assert "14 days" in saved.json()["data"]["content"]
    assert (
        client.get(
            route + "/evidence",
            params={**query, "case_id": "another-question"},
            headers=headers,
        ).status_code
        == 404
    )

    candidate = stage_reparse(client, headers, main)
    publish_from_console(
        client, headers, session_factory, settings, candidate["reparse_id"]
    )
    historical = client.get(route + "/evidence", params=query, headers=headers)
    assert historical.status_code == 200, historical.json()
    assert historical.json()["data"] == saved.json()["data"]

    probe = EvaluationAccess.probe

    def retire_during_read(
        access: EvaluationAccess, annotation: Annotation, proof: AccessProof
    ) -> None:
        probe(access, annotation, proof)
        if annotation.document_id == second:
            deleted = client.delete(
                f"/api/v1/admin/documents/{second}", headers=headers
            )
            assert deleted.status_code == 200, deleted.json()

    with monkeypatch.context() as during_read:
        during_read.setattr(EvaluationAccess, "probe", retire_during_read)
        changed = client.get(route + "/evidence", params=query, headers=headers)
    assert changed.status_code == 409, changed.json()
    assert changed.json()["data"]["reason"] == "source_changed"
    assert "14 days" not in changed.text
    assert (
        client.get(route + "/evidence", params=query, headers=headers).status_code
        == 404
    )
    restricted = client.get(route + "/cases", headers=headers).json()["data"]
    assert restricted["items"][1]["status"] == "restricted"
    assert restricted["run"]["restricted_count"] == 2
    assert all(item["document_id"] != second for item in restricted["run"]["manifest"])
    assert restricted["run"]["metrics"]["no_answer_correct"]["denominator"] == 0

    deleted_original = client.delete(f"/api/v1/admin/documents/{main}", headers=headers)
    assert deleted_original.status_code == 200
    replacement = published_document(original, headers, db_session, settings)
    assert replacement != main
    assert (
        client.get(route + "/evidence", params=query, headers=headers).status_code
        == 404
    )


def test_evaluation_compare_requires_an_actual_configuration_change(
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Sequence

    from rag_anchor.embeddings.fake import FakeEmbeddingProvider
    from rag_anchor.generation.fake import FakeAnswerGenerator
    from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer
    from rag_anchor.generation.provider import AnswerProviderError
    from rag_anchor.jobs.worker import JobWorker

    def vectors(
        model: FakeEmbeddingProvider, texts: Sequence[str]
    ) -> list[list[float]]:
        rows: list[list[float]] = []
        for content in texts:
            vector = [0.0] * model.dimensions
            vector[1 if "release records" in content.casefold() else 0] = 1.0
            rows.append(vector)
        return rows

    generate = FakeAnswerGenerator.generate

    def answer(model: FakeAnswerGenerator, request: AnswerRequest) -> GeneratedAnswer:
        if request.question == "Release records":
            raise AnswerProviderError("synthetic timeout", reason="answer_timeout")
        return generate(model, request)

    monkeypatch.setattr(FakeEmbeddingProvider, "embed_documents", vectors)
    monkeypatch.setattr(FakeAnswerGenerator, "generate", answer)

    original, headers = console
    settings = replace(migrated_database, evaluation_enabled=True)
    document = published_document(original, headers, db_session, settings)
    published_document(
        original,
        headers,
        db_session,
        settings,
        title="Release log",
        marker="Release records are kept separately.",
    )
    dataset = add_dataset(
        original,
        headers,
        "Q1,How long do nightly snapshots last?,14 days,Synthetic handbook,"
        "Nightly snapshots last 14 days.,否",
        "Q2,Release records,14 days,Synthetic handbook,"
        "Nightly snapshots last 14 days.,否",
    )
    client = cast(
        httpx.Client,
        TestClient(
            create_app(
                settings=settings,
                session_factory=session_factory,
            )
        ),
    )
    worker = JobWorker(session_factory, settings, "compare-working", role="evaluation")
    assert not worker.run_once()
    baseline = start_evaluation(client, headers, dataset, "baseline", top_k=1)
    assert worker.run_once()
    staged = stage_reparse(client, headers, document)
    publish_from_console(client, headers, session_factory, settings)
    unchanged = start_evaluation(client, headers, dataset, "ordinary-rebuild", top_k=1)
    assert worker.run_once()
    path = EVALUATION + "/compare"
    before = client.get(
        path,
        headers=headers,
        params={
            "baseline_run_id": baseline["run_id"],
            "candidate_run_id": unchanged["run_id"],
        },
    )
    assert before.status_code == 200, before.json()
    ordinary = before.json()["data"]
    assert ordinary["baseline"]["index_id"] != ordinary["candidate"]["index_id"]
    assert "same_chunk_configuration" in ordinary["reasons"]
    assert ordinary["metrics"]["evidence_hit"]["delta"] is None

    publish_from_console(
        client, headers, session_factory, settings, staged["reparse_id"]
    )
    current = start_evaluation(
        client, headers, dataset, "explicit-publication", top_k=1
    )
    assert worker.run_once()
    after = client.get(
        path,
        headers=headers,
        params={
            "baseline_run_id": baseline["run_id"],
            "candidate_run_id": current["run_id"],
        },
    )
    assert after.status_code == 200, after.json()
    report = after.json()["data"]
    assert report["kind"] == "controlled"
    assert [
        row["name"] for row in report["documents"] if row["configuration_changed"]
    ] == [
        "Synthetic handbook",
    ]
    assert (
        len({row["chunk_config_hash"] for row in report["candidate"]["manifest"]}) == 2
    )
    evidence = report["metrics"]["evidence_hit"]
    assert (
        evidence["baseline"]["denominator"] == evidence["candidate"]["denominator"] == 2
    )
    assert evidence["delta"] == 0

    assert evidence["baseline"]["numerator"] == evidence["candidate"]["numerator"] == 1
    citation = report["metrics"]["citation_valid"]
    assert (
        citation["baseline"]["denominator"] == citation["candidate"]["denominator"] == 1
    )
    assert (
        citation["baseline"]["applicable"] == citation["candidate"]["applicable"] == 2
    )
    assert (
        citation["reason"] == "incomplete_stage_coverage" and citation["delta"] is None
    )

    mirror = client.post(
        "/api/v1/admin/knowledge-bases", headers=headers, json={"name": "Mirror"}
    )
    assert mirror.status_code in {200, 201}, mirror.json()
    mirror_id = cast(str, mirror.json()["data"]["id"])
    published_document(original, headers, db_session, settings, library=mirror_id)
    published_document(
        original,
        headers,
        db_session,
        settings,
        library=mirror_id,
        title="Release log",
        marker="Release records are kept separately.",
    )
    cross_run = start_evaluation(
        client, headers, dataset, "cross-library", library=mirror_id, top_k=1
    )
    assert worker.run_once()
    cross = client.get(
        path,
        headers=headers,
        params={
            "baseline_run_id": baseline["run_id"],
            "candidate_run_id": cross_run["run_id"],
        },
    ).json()["data"]
    assert cross["kind"] == "cross_library"
    assert cross["reasons"] == ["cross_library_observation"]
    assert all(row["delta"] is None for row in cross["metrics"].values())


@pytest.mark.parametrize(
    "recover", [False, True], ids=["expires", "recovers-at-deadline"]
)
def test_evaluation_pending_job_expires_without_compatible_worker(
    recover: bool,
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import update

    from rag_anchor.db.models import WorkerHeartbeat
    from rag_anchor.jobs.evaluation import maintain_evaluation_queue
    from rag_anchor.jobs.worker import JobWorker

    original, headers = console
    settings = replace(migrated_database, evaluation_enabled=True)
    DefaultIndexingService.create(db_session, settings=settings).build_index("default")
    db_session.commit()
    dataset = add_dataset(original, headers, "Q1,Who handles the night shift?,,,,是")
    client = cast(
        httpx.Client,
        TestClient(
            create_app(
                settings=settings,
                session_factory=session_factory,
            )
        ),
    )
    worker = JobWorker(session_factory, settings, "current-model", role="evaluation")
    assert not worker.run_once()
    receipt = start_evaluation(client, headers, dataset, "startup-compatible")
    run = EVALUATION + f"/runs/{receipt['run_id']}"
    now = datetime.now(UTC)
    with session_factory.begin() as session:
        session.execute(
            update(WorkerHeartbeat).values(updated_at=now - timedelta(seconds=45))
        )
        maintain_evaluation_queue(session, settings, now=now)
    waiting = client.get(run, headers=headers).json()["data"]
    assert waiting["status"] == "pending"
    assert waiting["waiting_reason"] == "waiting_for_compatible_worker"
    incompatible = JobWorker(
        session_factory,
        replace(settings, answer_version="another-version"),
        "different-model",
        role="evaluation",
    )
    assert not incompatible.run_once()
    deadline = now + timedelta(seconds=60)
    with session_factory.begin() as session:
        maintain_evaluation_queue(
            session, settings, now=deadline - timedelta(seconds=1)
        )
        if recover:
            session.execute(
                update(WorkerHeartbeat)
                .where(WorkerHeartbeat.worker_id == "current-model")
                .values(updated_at=deadline)
            )
        maintain_evaluation_queue(session, settings, now=deadline)
    result = client.get(run, headers=headers).json()["data"]
    assert result["waiting_reason"] is None
    assert result["status"] == ("pending" if recover else "failed")
    if recover:
        assert worker.run_once()
        assert client.get(run, headers=headers).json()["data"]["status"] == "succeeded"
    else:
        assert result["terminal_reason"] == "evaluation_worker_unavailable"
        job = client.get(
            "/api/v1/admin/jobs/" + receipt["job_id"], headers=headers
        ).json()["data"]
        assert job["attempt"] == 0


@pytest.mark.parametrize(
    "retry_mode", ["success", "lease_expired", "probe_timeout", "source_revoked"]
)
def test_ragas_scoring_runs_in_worker_and_retries_missing_scores(
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
    retry_mode: str,
) -> None:
    from collections.abc import Callable
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import select

    from rag_anchor.api.exceptions import DocumentImportError
    from rag_anchor.db.models import Job
    from rag_anchor.evaluation import scoring_execution
    from rag_anchor.evaluation.ragas_scoring import RagasScorer
    from rag_anchor.evaluation.scoring_config import JudgeSettings
    from rag_anchor.evaluation.scoring_models import (
        CaseScores,
        MetricScore,
        ScoreSample,
    )
    from rag_anchor.jobs.worker import JobWorker

    original, headers = console
    settings = replace(
        migrated_database,
        evaluation_enabled=True,
        ragas_judge=JudgeSettings(
            "https://scoring.invalid/v1", "synthetic-judge", "test-v1", "test-token"
        ),
    )
    document_id = published_document(original, headers, db_session, settings)
    dataset = add_dataset(
        original,
        headers,
        "Q1,How long do nightly snapshots last?,14 days,Synthetic handbook,"
        "Nightly snapshots last 14 days.,否",
        "N1,What is the hotline?,,,,是",
    )
    client = cast(
        httpx.Client,
        TestClient(create_app(settings=settings, session_factory=session_factory)),
    )
    worker = JobWorker(session_factory, settings, "score-eval", role="evaluation")
    assert not worker.run_once()
    receipt = start_evaluation(client, headers, dataset, "score-run")
    run = EVALUATION + "/runs/" + receipt["run_id"]
    scoring = run + "/scoring"
    assert client.post(scoring, json={}).status_code == 401
    assert client.post(scoring, json={}, headers=headers).status_code == 409
    assert worker.run_once()
    closed = cast(
        httpx.Client,
        TestClient(
            create_app(
                settings=replace(settings, evaluation_enabled=False),
                session_factory=session_factory,
            )
        ),
    )
    assert closed.get(run, headers=headers).json()["data"]["scoring_action"] is None
    rejected = closed.post(scoring, headers=headers, json={})
    assert rejected.status_code == 409, rejected.json()
    assert rejected.json()["data"]["reason"] == "evaluation_submissions_disabled"

    calls: list[tuple[ScoreSample, CaseScores | None]] = []

    async def score(
        _scorer: RagasScorer,
        sample: ScoreSample,
        previous: CaseScores | None = None,
        *,
        authorize: Callable[[], None],
    ) -> CaseScores:
        authorize()
        calls.append((sample, previous))
        if previous and retry_mode == "source_revoked":
            response = client.post(
                f"/api/v1/admin/documents/{document_id}/deactivate", headers=headers
            )
            assert response.status_code == 200, response.json()
            authorize()
            pytest.fail("Scoring continued after the source was revoked")
        if previous and retry_mode == "lease_expired":
            with session_factory.begin() as session:
                job = session.scalars(
                    select(Job).where(
                        Job.kind == "score_evaluation", Job.status == "running"
                    )
                ).one()
                job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        return CaseScores(
            faithfulness=MetricScore(value=0.0),
            answer_correctness=(
                MetricScore(value=0.75)
                if previous
                else MetricScore(reason="scoring_error")
            ),
        )

    monkeypatch.setattr(RagasScorer, "score", score)
    submitted = client.post(scoring, headers=headers, json={})
    assert submitted.status_code == 202, submitted.json()
    first = submitted.json()["data"]["job_id"]
    assert (
        client.post(scoring, headers=headers, json={}).json()["data"]["job_id"] == first
    )
    assert not JobWorker(session_factory, settings, "ordinary-score").run_once()
    assert worker.run_once()
    assert len(calls) == 1
    assert "Nightly snapshots last 14 days." in "\n".join(calls[0][0].contexts)
    cases = client.get(run + "/cases", headers=headers).json()["data"]
    summary = cases["run"]["scoring"]
    assert summary["status"] == "succeeded"
    assert summary["metrics"]["faithfulness"] == {
        "mean": 0.0,
        "scored": 1,
        "applicable": 1,
    }
    assert summary["metrics"]["answer_correctness"]["scored"] == 0
    assert {item["case_id"]: item for item in cases["items"]}["N1"]["scoring"][
        "faithfulness"
    ]["reason"] == "not_applicable"

    retry = client.post(scoring, headers=headers, json={"previous_job_id": first})
    assert retry.status_code == 202, retry.json()
    second = retry.json()["data"]["job_id"]
    assert second != first
    assert (
        client.post(scoring, headers=headers, json={"previous_job_id": first}).json()[
            "data"
        ]["job_id"]
        == second
    )

    def fail_probe(*args: object, **kwargs: object) -> None:
        raise DocumentImportError("source_probe_unavailable", 503)

    with monkeypatch.context() as retry_patch:
        if retry_mode == "probe_timeout":
            retry_patch.setattr(scoring_execution, "probe_annotations", fail_probe)
        assert worker.run_once()

    if retry_mode == "probe_timeout":
        assert len(calls) == 1
        report = client.get(run, headers=headers).json()["data"]
        assert report["scoring_action"] == "retry"
        assert report["scoring"]["metrics"]["faithfulness"]["mean"] == 0.0
        assert report["scoring"]["metrics"]["answer_correctness"]["mean"] is None
    else:
        assert len(calls) == 2
        previous = calls[1][1]
        assert previous is not None and previous.faithfulness.value == 0.0
    if retry_mode == "lease_expired":
        assert not JobWorker(session_factory, settings, "lease-reclaimer").run_once()
        report = client.get(run, headers=headers).json()["data"]
        assert report["scoring"]["status"] == "failed"
        assert report["scoring"]["reason"] == "lease_expired"
        assert report["scoring_action"] == "retry"
        assert report["scoring"]["metrics"]["faithfulness"]["mean"] == 0.0
        assert report["scoring"]["metrics"]["answer_correctness"]["mean"] is None
    if retry_mode == "success":
        report = client.get(run, headers=headers).json()["data"]
        assert report["scoring"]["metrics"]["answer_correctness"]["mean"] == 0.75

    if retry_mode != "source_revoked":
        response = client.post(
            f"/api/v1/admin/documents/{document_id}/deactivate", headers=headers
        )
        assert response.status_code == 200, response.json()
    restricted = client.get(run + "/cases", headers=headers).json()["data"]
    assert restricted["run"]["scoring"]["metrics"]["faithfulness"]["scored"] == 0
    q1 = next(item for item in restricted["items"] if item["case_id"] == "Q1")
    assert q1["status"] == "restricted" and "scoring" not in q1


def test_ragas_queue_times_worker_loss_instead_of_job_age(
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import update

    from rag_anchor.db.models import Job, WorkerHeartbeat
    from rag_anchor.evaluation.scoring_config import JudgeSettings
    from rag_anchor.jobs.evaluation import maintain_evaluation_queue
    from rag_anchor.jobs.worker import JobWorker

    original, headers = console
    settings = replace(
        migrated_database,
        evaluation_enabled=True,
        ragas_judge=JudgeSettings(
            "https://scoring.invalid/v1", "synthetic-judge", "test-v1", "test-token"
        ),
    )
    published_document(original, headers, db_session, settings)
    dataset = add_dataset(
        original,
        headers,
        "Q1,How long do nightly snapshots last?,14 days,Synthetic handbook,"
        "Nightly snapshots last 14 days.,否",
    )
    client = cast(
        httpx.Client,
        TestClient(create_app(settings=settings, session_factory=session_factory)),
    )
    worker = JobWorker(session_factory, settings, "scoring-clock", role="evaluation")
    assert not worker.run_once()
    run = start_evaluation(client, headers, dataset, "scoring-queue-clock")
    assert worker.run_once()
    submitted = client.post(
        EVALUATION + f"/runs/{run['run_id']}/scoring", headers=headers, json={}
    )
    assert submitted.status_code == 202, submitted.json()
    job_id: str = submitted.json()["data"]["job_id"]
    first_missing = datetime.now(UTC) + timedelta(seconds=120)
    with session_factory.begin() as session:
        job = session.get(Job, job_id)
        assert job is not None
        maintain_evaluation_queue(session, settings, now=first_missing)
        assert job.status == "pending"

        recovered = first_missing + timedelta(seconds=59)
        session.execute(update(WorkerHeartbeat).values(updated_at=recovered))
        maintain_evaluation_queue(session, settings, now=recovered)
        missing_again = recovered + timedelta(seconds=31)
        maintain_evaluation_queue(session, settings, now=missing_again)
        maintain_evaluation_queue(
            session, settings, now=missing_again + timedelta(seconds=59)
        )
        assert job.status == "pending"

        maintain_evaluation_queue(
            session, settings, now=missing_again + timedelta(seconds=60)
        )
        assert job.status == "failed"
        assert job.error_message == "scoring_worker_unavailable"
        assert job.attempt == 0


def test_cross_document_evaluation_requires_every_evidence_and_citation(
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rag_anchor.generation.fake import FakeAnswerGenerator
    from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer
    from rag_anchor.jobs.worker import JobWorker

    original, headers = console
    settings = replace(migrated_database, evaluation_enabled=True)
    first_doc = published_document(original, headers, db_session, settings)
    second_doc = published_document(
        original,
        headers,
        db_session,
        settings,
        title="Synthetic archive",
        marker="The duty officer handles archiving.",
    )
    client = TestClient(create_app(settings=settings, session_factory=session_factory))
    csv_rows = (
        "case_id,question,reference,expected_document,evidence_anchor,"
        "expected_no_answer,expected_document_2,evidence_anchor_2\n"
        "Q1,How long do snapshots last and who handles archiving?,"
        "14 days and the duty officer,Synthetic handbook,"
        "Nightly snapshots last 14 days.,否,Synthetic archive,"
        "The duty officer handles archiving.\n"
    )
    response = client.post(
        EVALUATION + "/datasets",
        headers=headers,
        data={"source_knowledge_base_id": "default", "name": "Cross document"},
        files={"file": ("cases.csv", csv_rows.encode(), "text/csv")},
    )
    assert response.status_code == 201, response.json()
    dataset = response.json()["data"]
    worker = JobWorker(session_factory, settings, "multi-evidence", role="evaluation")
    assert not worker.run_once()

    def run_with(top_k: int, key: str) -> tuple[dict[str, Any], dict[str, Any], str]:
        result = start_evaluation(
            cast(httpx.Client, client), headers, dataset, key, top_k=top_k
        )
        assert worker.run_once()
        route = EVALUATION + "/runs/" + result["run_id"]
        case = client.get(route + "/cases", headers=headers).json()["data"]["items"][0]
        return case, client.get(route, headers=headers).json()["data"]["metrics"], route

    case, metrics, _ = run_with(1, "multi-partial")
    assert case["evidence_rank"] is None
    assert metrics["evidence_hit"]["numerator"] == 0
    assert len(case["required_evidence"]) == 2
    assert sum(item["rank"] is not None for item in case["required_evidence"]) == 1

    case, metrics, _ = run_with(5, "multi-missing-citation")
    assert case["evidence_rank"] == 2
    assert metrics["evidence_hit"]["numerator"] == 1
    assert metrics["citation_valid"]["numerator"] == 1
    assert metrics["citation_evidence_hit"]["numerator"] == 0
    assert sum(item["cited"] for item in case["required_evidence"]) == 1

    def cite_all(self: FakeAnswerGenerator, request: AnswerRequest) -> GeneratedAnswer:
        return GeneratedAnswer(
            answer="14 days and the duty officer",
            citation_chunk_ids=tuple(item.chunk.chunk_id for item in request.evidence),
            no_answer=False,
            generator_version=self.generator_version,
        )

    monkeypatch.setattr(FakeAnswerGenerator, "generate", cite_all)
    case, metrics, route = run_with(5, "multi-complete")
    assert metrics["citation_evidence_hit"]["numerator"] == 1
    assert {hit["document_id"] for hit in case["hits"]} == {first_doc, second_doc}
    assert all(item["cited"] for item in case["required_evidence"])

    retired = client.post(
        f"/api/v1/admin/documents/{second_doc}/deactivate", headers=headers
    )
    assert retired.status_code == 200, retired.json()
    redacted = client.get(route + "/cases", headers=headers).json()["data"]["items"][0]
    assert redacted["status"] == "restricted"
    assert "required_evidence" not in redacted and "reference" not in redacted
    version = dataset["latest_version"]["id"]
    dataset_case = client.get(
        EVALUATION + f"/datasets/{dataset['id']}/versions/{version}/cases",
        headers=headers,
    ).json()["data"]["items"][0]
    assert dataset_case == {
        "case_id": "Q1",
        "status": "restricted",
        "reason": "source_unavailable",
    }


def test_subquery_evaluation_tracks_candidates_and_keeps_short_followups_direct(
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    from rag_anchor.jobs.worker import JobWorker

    original, headers = console
    settings = replace(migrated_database, evaluation_enabled=True)
    published_document(original, headers, db_session, settings)
    published_document(
        original,
        headers,
        db_session,
        settings,
        title="Synthetic archive",
        marker="The duty officer handles archiving.",
    )
    client = cast(
        httpx.Client,
        TestClient(create_app(settings=settings, session_factory=session_factory)),
    )
    dataset = add_dataset(
        client,
        headers,
        "Q1,How long do snapshots last? Who handles the archiving process?,"
        "14 days and the duty officer,Synthetic handbook,"
        "Nightly snapshots last 14 days.,否,"
        "Synthetic archive,The duty officer handles archiving.\n"
        "Q2,Does the duty officer file records? Why?,, , ,是,,",
        "Q3,How long do snapshots last? When will the archive update? "
        "「演示文本」,, , ,是,,",
        extra_headers=",expected_document_2,evidence_anchor_2",
    )
    worker = JobWorker(session_factory, settings, "strategy-test", role="evaluation")
    assert not worker.run_once()
    runs: dict[str, dict[str, dict[str, Any]]] = {}
    ids: dict[str, str] = {}
    for strategy in ("direct", "subqueries-v1"):
        run = start_evaluation(
            client, headers, dataset, strategy, top_k=1, strategy=strategy
        )
        ids[strategy] = run["run_id"]
        assert worker.run_once()
        result = client.get(
            EVALUATION + f"/runs/{run['run_id']}/cases", headers=headers
        )
        assert result.status_code == 200, result.json()
        page = result.json()["data"]
        assert page["run"]["retrieval_strategy"] == strategy
        runs[strategy] = {row["case_id"]: row for row in page["items"]}

    direct, split = runs["direct"], runs["subqueries-v1"]
    assert direct["Q1"]["retrieval_query_count"] == 1
    assert split["Q1"]["retrieval_query_count"] == 3
    assert split["Q1"]["evidence_rank"] is None
    assert (
        sum(
            evidence["rank"] is not None
            for evidence in split["Q1"]["required_evidence"]
        )
        == 1
    )
    assert all(
        evidence["candidate_rank"] for evidence in split["Q1"]["required_evidence"]
    )
    assert split["Q2"]["retrieval_query_count"] == 1
    assert split["Q2"]["hits"] == direct["Q2"]["hits"]
    assert split["Q3"]["retrieval_query_count"] == 1
    assert split["Q3"]["hits"] == direct["Q3"]["hits"]

    response = client.get(
        EVALUATION + "/compare",
        params={
            "baseline_run_id": ids["direct"],
            "candidate_run_id": ids["subqueries-v1"],
        },
        headers=headers,
    )
    assert response.status_code == 200, response.json()
    comparison = response.json()["data"]
    assert comparison["reasons"] == []
    assert comparison["metrics"]["evidence_hit"]["delta"] == 0


def test_equivalent_original_passes_only_its_own_required_group(
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rag_anchor.generation.fake import FakeAnswerGenerator
    from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer
    from rag_anchor.jobs.worker import JobWorker

    original, headers = console
    settings = replace(migrated_database, evaluation_enabled=True)
    primary = "Nightly snapshots last 14 days."
    equivalent = "Retention for nightly snapshots is two weeks."
    archive = "The duty officer handles archiving."
    published_document(
        original,
        headers,
        db_session,
        settings,
        marker=f"{primary}\n\n## Notes\n\n"
        + " ".join(["background"] * 750)
        + f"\n\n## Snapshot retention\n\n{equivalent}",
    )
    published_document(
        original,
        headers,
        db_session,
        settings,
        title="Synthetic archive",
        marker=archive,
    )
    client = cast(
        httpx.Client,
        TestClient(
            create_app(
                settings=settings,
                session_factory=session_factory,
            )
        ),
    )
    header = ",expected_document_2,evidence_anchor_2,equivalent_anchors"
    question = (
        "Q1,How long are snapshots retained and who archives them?,"
        "Two weeks and the duty officer,"
    )
    row = question + f"Synthetic handbook,{primary},否,Synthetic archive,{archive},"
    dataset = add_dataset(client, headers, row + equivalent, extra_headers=header)
    invalid = client.post(
        EVALUATION + "/datasets/validate",
        headers=headers,
        data={"source_knowledge_base_id": "default"},
        files={
            "file": (
                "cases.csv",
                (
                    "case_id,question,reference,expected_document,evidence_anchor,expected_no_answer"
                    + header
                    + "\n"
                    + row
                    + archive
                    + "\n"
                ).encode(),
                "text/csv",
            )
        },
    )
    assert invalid.status_code == 422, invalid.json()
    assert invalid.json()["data"]["valid_case_count"] == 0
    assert any(
        "equivalent_anchors" in issue["loc"]
        for issue in invalid.json()["data"]["errors"]
    )

    worker = JobWorker(
        session_factory, settings, "equivalent-evidence", role="evaluation"
    )
    assert not worker.run_once()
    include_archive = False

    def cite_equivalent(
        self: FakeAnswerGenerator, request: AnswerRequest
    ) -> GeneratedAnswer:
        selected = [
            item.chunk
            for item in request.evidence
            if (equivalent in item.chunk.text and primary not in item.chunk.text)
            or (include_archive and archive in item.chunk.text)
        ]
        assert len(selected) >= (2 if include_archive else 1)
        return GeneratedAnswer(
            answer="Two weeks and the duty officer" if include_archive else "Two weeks",
            citation_chunk_ids=tuple(chunk.chunk_id for chunk in selected),
            no_answer=False,
            generator_version=self.generator_version,
        )

    monkeypatch.setattr(FakeAnswerGenerator, "generate", cite_equivalent)
    for include_archive in (False, True):
        result = start_evaluation(
            client, headers, dataset, f"equivalent-{include_archive}"
        )
        assert worker.run_once()
        route = EVALUATION + "/runs/" + result["run_id"]
        case = client.get(route + "/cases", headers=headers).json()["data"]["items"][0]
        first, second = case["required_evidence"]
        assert first["rank"] is not None and second["rank"] is not None
        assert first["cited"] and second["cited"] is include_archive
        assert first["equivalent_anchors"] == [equivalent]
        assert first["matched_anchor"] == equivalent
        assert first["chunk_id"] in case["citation_chunk_ids"]
        metrics = client.get(route, headers=headers).json()["data"]["metrics"]
        assert metrics["evidence_hit"]["numerator"] == 1
        assert metrics["citation_evidence_hit"]["numerator"] == int(include_archive)


def test_evaluation_replays_document_scope_and_distinguishes_retirement(
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rag_anchor.generation.fake import FakeAnswerGenerator
    from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer
    from rag_anchor.jobs.worker import JobWorker

    original, headers = console
    settings = replace(migrated_database, evaluation_enabled=True)
    support = published_document(original, headers, db_session, settings)
    other = published_document(
        original,
        headers,
        db_session,
        settings,
        title="Archive examples",
        marker="Archive examples describe unrelated storage settings.",
    )
    client = cast(
        httpx.Client,
        TestClient(create_app(settings=settings, session_factory=session_factory)),
    )
    dataset = add_dataset(
        client,
        headers,
        "full,How long are nightly snapshots kept?,14 days,Synthetic handbook,"
        "Nightly snapshots last 14 days.,否,",
        f"bounded,How long are nightly snapshots kept?,,,,是,{other}",
        extra_headers=",document_ids",
    )
    version = dataset["latest_version"]["id"]
    cases = client.get(
        EVALUATION + f"/datasets/{dataset['id']}/versions/{version}/cases",
        headers=headers,
    )
    assert cases.status_code == 200
    assert cases.json()["data"]["items"][1]["document_ids"] == [other]

    generate = FakeAnswerGenerator.generate

    def answer(self: FakeAnswerGenerator, request: AnswerRequest) -> GeneratedAnswer:
        if all(hit.chunk.document_id != support for hit in request.evidence):
            return generate(self, replace(request, evidence=()))
        return generate(self, request)

    monkeypatch.setattr(FakeAnswerGenerator, "generate", answer)
    worker = JobWorker(
        session_factory, settings, "scoped-evaluation", role="evaluation"
    )
    assert not worker.run_once()
    run = start_evaluation(client, headers, dataset, "scoped-eval")
    assert worker.run_once()
    path = EVALUATION + "/runs/" + run["run_id"]
    full, bounded = client.get(path + "/cases", headers=headers).json()["data"]["items"]
    assert any(hit["document_id"] == support for hit in full["hits"])
    assert bounded["document_ids"] == [other]
    assert all(hit["document_id"] == other for hit in bounded["hits"])
    assert bounded["no_answer"] is True
    assert bounded["citation_chunk_ids"] == []
    assert full["document_ids"] is None

    target = client.post(
        "/api/v1/admin/knowledge-bases",
        json={"name": "Unrelated evaluation library"},
        headers=headers,
    ).json()["data"]["id"]
    wrong_library = client.post(
        EVALUATION + "/preflight",
        headers=headers,
        json={**evaluation_input(dataset), "knowledge_base_id": target},
    )
    assert wrong_library.status_code == 409
    assert (
        wrong_library.json()["data"]["reason"]
        == "evaluation_document_scope_library_mismatch"
    )

    queued = start_evaluation(client, headers, dataset, "scope-retired-after-submit")
    assert (
        client.post(
            f"/api/v1/admin/documents/{other}/deactivate", headers=headers
        ).status_code
        == 200
    )
    blocked = client.post(
        EVALUATION + "/preflight", headers=headers, json=evaluation_input(dataset)
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["msg"] == "evaluation_document_scope_unavailable"
    assert worker.run_once()
    retired_run = client.get(
        EVALUATION + "/runs/" + queued["run_id"], headers=headers
    ).json()["data"]
    assert retired_run["status"] == "failed"
    assert retired_run["terminal_reason"] == "evaluation_document_scope_unavailable"


def test_release_proof_binds_query_to_current_published_corpus(
    console: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    migrated_database: Settings,
) -> None:
    from rag_anchor.api.release_quality import (
        ANSWER_IDENTITY_HEADER,
        CORPUS_HEADER,
        INDEX_HEADER,
        MODEL_HEADER,
        PROOF_HEADER,
    )

    client, headers = console
    library = "/api/v1/admin/query/release-corpus/default"
    assert client.get(library).status_code == 401
    document_id = published_document(client, headers, db_session, migrated_database)
    proof = client.get(library, headers=headers).json()["data"]
    response = client.post(
        "/api/v1/admin/query",
        json={
            "knowledge_base_id": "default",
            "question": "How long do nightly snapshots last?",
            "top_k": 5,
        },
        headers={**headers, PROOF_HEADER: "true"},
    )
    assert response.status_code == 200, response.json()
    assert response.json()["data"]["citations"]
    assert response.headers[INDEX_HEADER] == proof["index_id"]
    assert response.headers[CORPUS_HEADER] == proof["corpus_digest"]
    assert response.headers[MODEL_HEADER] == proof["model_config_digest"]
    assert len(response.headers[ANSWER_IDENTITY_HEADER]) == 64
    retired = client.post(
        f"/api/v1/admin/documents/{document_id}/deactivate", headers=headers
    )
    assert retired.status_code == 200, retired.json()
    changed = client.get(library, headers=headers).json()["data"]
    assert changed["index_id"] == proof["index_id"]
    assert changed["corpus_digest"] != proof["corpus_digest"]
