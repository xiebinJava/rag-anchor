"""Saved question turns are scoped and replayable independently of HTTP delivery."""

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import cast

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import create_app
from rag_anchor.config import Settings
from rag_anchor.db.models import IndexVersion, KnowledgeBase
from rag_anchor.rag.models import QueryResult
from rag_anchor.rag.query import QueryService

PATH = "/api/v1/admin/ask-conversations"


def test_saved_turn_recovers_without_running_a_second_query(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = replace(migrated_database, ask_conversations_enabled=True)
    index = IndexVersion(
        id="history-test-index",
        knowledge_base_id="default",
        embedding_version=settings.embedding_version,
        model_key=settings.embedding_model_key,
        chunk_config_hash=settings.chunk_config().stable_hash(),
        status="active",
    )
    db_session.add(index)
    db_session.flush()
    db_session.get_one(KnowledgeBase, "default").active_index_version_id = index.id
    db_session.commit()
    client = cast(
        httpx.Client,
        TestClient(create_app(settings=settings, session_factory=session_factory)),
    )
    login = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "history-tester", "password": "fixture-password"},
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['data']['token']}"}
    create = {
        "client_conversation_id": "browser-creation-1",
        "knowledge_base_id": "default",
    }
    first = client.post(PATH, json=create, headers=headers)
    assert first.status_code == 201, first.text
    cid = first.json()["data"]["id"]
    again = client.post(
        PATH, json={**create, "legacy_metadata": "ignored"}, headers=headers
    )
    for invalid_scope in (None, ["arbitrary-document"]):
        assert (
            client.post(
                PATH, json={**create, "document_ids": invalid_scope}, headers=headers
            ).status_code
            == 422
        )
    assert again.status_code == 200
    assert again.json()["data"]["id"] == cid

    turns = f"{PATH}/{cid}/turns"
    body = {
        "client_turn_id": "browser-turn-1",
        "expected_previous_turn_id": None,
        "question": "维护窗口是什么时候？",
    }
    first_turn = client.post(turns, json=body, headers=headers)
    assert first_turn.status_code == 201, first_turn.text
    turn = first_turn.json()["data"]
    assert turn["status"] == "no_answer"
    assert first_turn.headers["Cache-Control"] == "no-store"
    retry = client.post(turns, json=body, headers=headers)
    assert retry.status_code == 200, retry.text
    assert retry.json()["data"]["trace_id"] == turn["trace_id"]
    recovered = client.get(
        turns, params={"client_turn_id": body["client_turn_id"]}, headers=headers
    )
    assert recovered.json()["data"]["items"][0]["id"] == turn["id"]
    conflict = client.post(
        turns, json={**body, "question": "改变原问题"}, headers=headers
    )
    assert conflict.status_code == 409
    clarification = client.post(
        turns,
        headers=headers,
        json={
            "client_turn_id": "follow-up",
            "expected_previous_turn_id": turn["id"],
            "question": "它呢？",
        },
    )
    assert clarification.status_code == 201
    assert clarification.json()["data"]["status"] == "needs_clarification"

    arrived, resume = Event(), Event()
    calls = 0

    def blocked_provider(
        _self: QueryService,
        _question: str,
        _top_k: int,
        *,
        knowledge_base_id: str | None = None,
        subquery_pilot: bool = False,
        deadline: float | None = None,
        document_ids: tuple[str, ...] = (),
    ) -> QueryResult:
        assert deadline is not None
        nonlocal calls
        assert knowledge_base_id == "default" and subquery_pilot and not document_ids
        calls += 1
        arrived.set()
        assert resume.wait(timeout=8)
        return QueryResult(
            no_answer=True, answer=None, evidence=(), index_version_id=index.id
        )

    monkeypatch.setattr(QueryService, "query", blocked_provider)
    concurrent = {
        **body,
        "client_turn_id": "second-run",
        "expected_previous_turn_id": clarification.json()["data"]["id"],
    }
    with ThreadPoolExecutor(max_workers=1) as executor:
        initial = executor.submit(client.post, turns, json=concurrent, headers=headers)
        try:
            assert arrived.wait(timeout=8)
            in_flight = client.post(turns, json=concurrent, headers=headers)
            assert in_flight.status_code == 202, in_flight.text
            assert in_flight.json()["data"]["status"] == "running"
            conflict = client.post(
                turns,
                json={**concurrent, "client_turn_id": "competing"},
                headers=headers,
            )
            assert conflict.status_code == 409
        finally:
            resume.set()
        assert initial.result(timeout=8).status_code == 201
    assert calls == 1
    assert client.delete(f"{PATH}/{cid}", headers=headers).status_code == 200
    assert client.get(turns, headers=headers).status_code == 404


@pytest.mark.parametrize("scoped", [False, True], ids=["whole", "scoped"])
def test_a_retired_source_restricts_all_transitively_derived_turns(
    scoped: bool,
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rag_anchor import conversations
    from rag_anchor.db.models import Chunk, ChunkEmbedding, Document, DocumentRevision
    from rag_anchor.rag.models import Chunk as DomainChunk
    from rag_anchor.rag.models import RetrievedChunk

    settings = replace(migrated_database, ask_conversations_enabled=True)
    index = IndexVersion(
        id="history-context-index",
        knowledge_base_id="default",
        embedding_version=settings.embedding_version,
        model_key=settings.embedding_model_key,
        chunk_config_hash=settings.chunk_config().stable_hash(),
        status="active",
    )
    db_session.add(index)
    db_session.flush()
    db_session.get_one(KnowledgeBase, "default").active_index_version_id = index.id
    for name in ("a", "b", "outside"):
        document = Document(
            id=name,
            knowledge_base_id="default",
            title=name,
            source_type="upload",
            external_id=f"{name}-source",
        )
        db_session.add(document)
        db_session.flush()
        active = DocumentRevision(
            id=f"{name}-rev",
            document_id=name,
            content_hash=f"hash-{name}",
            status="active",
            chunk_config_hash=index.chunk_config_hash,
        )
        db_session.add(active)
        db_session.flush()
        document.active_revision_id = active.id
        db_session.add(
            Chunk(
                id=f"{name}-chunk",
                revision_id=active.id,
                position=0,
                text=f"Fixture for {name}",
                token_count=6,
            )
        )
        db_session.flush()
        db_session.add(
            ChunkEmbedding(
                id=f"{name}-embedding",
                chunk_id=f"{name}-chunk",
                index_version_id=index.id,
                embedding_version=index.embedding_version,
                model_key=index.model_key,
                dimensions=settings.embedding_dimensions,
                vector=[1.0] + [0.0] * (settings.embedding_dimensions - 1),
            )
        )
    db_session.commit()

    def current_only(
        _service: QueryService,
        question: str,
        top_k: int,
        *,
        knowledge_base_id: str | None = None,
        subquery_pilot: bool = False,
        deadline: float | None = None,
        document_ids: tuple[str, ...] = (),
    ) -> QueryResult:
        assert deadline is not None
        assert top_k == 5 and subquery_pilot and knowledge_base_id == "default"
        if scoped:
            assert document_ids == ("a", "b")
        name = "a" if not scoped and question == "第一份资料问的是谁？" else "b"
        chunk = DomainChunk(
            chunk_id=f"{name}-chunk",
            document_id=name,
            revision_id=f"{name}-rev",
            title=name,
            source_url=f"fixture://{name}",
            text=f"Fixture for {name}",
            position=0,
        )
        evidence = (RetrievedChunk(chunk, score=1),)
        return QueryResult(
            no_answer=False,
            answer=chunk.text,
            evidence=evidence,
            cited_chunks=evidence,
            index_version_id=index.id,
        )

    def resolve_fixture(
        _settings: Settings,
        question: str,
        context: Sequence[dict[str, str]],
        _budget: float,
    ) -> str:
        return "独立解析后查询资料 B" if context else question

    monkeypatch.setattr(QueryService, "query", current_only)
    monkeypatch.setattr(conversations, "resolve_followup", resolve_fixture)
    client = cast(
        httpx.Client,
        TestClient(create_app(settings=settings, session_factory=session_factory)),
    )
    login = client.post(
        "/api/v1/auth/bootstrap",
        json={
            "username": "history-context",
            "password": "isolated-fixture-pass",
        },
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['data']['token']}"}
    created = client.post(
        PATH + ("/scoped" if scoped else ""),
        headers=headers,
        json={
            "client_conversation_id": "context-test",
            **({"document_ids": ["a", "b"]} if scoped else {}),
            "knowledge_base_id": "default",
        },
    )
    assert created.status_code == 201, created.text
    if scoped:
        assert created.json()["data"]["document_ids"] == ["a", "b"]
        # A previous app image inserts turns without the scope column.
        with pytest.raises(IntegrityError, match="fk_ask_turn_conversation_scope"):
            with db_session.begin_nested():
                db_session.execute(
                    text("""
                        INSERT INTO ask_turns (
                            id, conversation_id, client_turn_id, sequence,
                            request_digest,
                            question, status, trace_id, evidence, context_evidence,
                            context_turn_ids, execution_until, lease_until
                        ) VALUES (
                            'legacy-turn', :conversation, 'legacy-turn', 1, 'legacy',
                            'question', 'running', 'trace', '[]', '[]', '[]',
                            :until, :until
                        )
                    """),
                    {
                        "conversation": created.json()["data"]["id"],
                        "until": datetime.now(UTC) + timedelta(minutes=1),
                    },
                )
    turns = f"{PATH}/{created.json()['data']['id']}/turns"
    previous = None
    for number in range(4):
        requested = client.post(
            turns,
            headers=headers,
            json={
                "client_turn_id": f"sequence-{number}",
                "expected_previous_turn_id": previous,
                "question": "第一份资料问的是谁？"
                if number == 0
                else "它的后续规则是什么？",
            },
        )
        assert requested.status_code == 201, requested.text
        data = requested.json()["data"]
        assert data["status"] == "answered", data
        assert data["answer"]["citations"][0]["document_id"] == (
            "a" if number == 0 and not scoped else "b"
        )
        previous = data["id"]

    retired = client.post("/api/v1/admin/documents/a/deactivate", headers=headers)
    assert retired.status_code == 200, retired.text
    hidden = client.get(turns, headers=headers).json()["data"]["items"]
    assert len(hidden) == 4
    assert all(
        turn["status"] == "restricted" and turn["question"] is None for turn in hidden
    )
    independent = client.post(
        turns,
        headers=headers,
        json={
            "client_turn_id": "standalone",
            "expected_previous_turn_id": previous,
            "question": "资料 B 讲了什么？",
            "use_context": False,
        },
    )
    if scoped:
        assert independent.status_code == 409, independent.text
        assert independent.json()["data"]["reason"] == "document_scope_unavailable"
        return
    assert independent.status_code == 201, independent.text
    assert independent.json()["data"]["answer"]["citations"][0]["document_id"] == "b"


def test_new_turn_throttle_uses_the_query_error_envelope(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    settings = replace(
        migrated_database, ask_conversations_enabled=True, query_rate_limit_per_minute=1
    )
    index = IndexVersion(
        id="rate-limit-test-index",
        knowledge_base_id="default",
        embedding_version=settings.embedding_version,
        model_key=settings.embedding_model_key,
        chunk_config_hash=settings.chunk_config().stable_hash(),
        status="active",
    )
    db_session.add(index)
    db_session.flush()
    db_session.get_one(KnowledgeBase, "default").active_index_version_id = index.id
    db_session.commit()
    client = cast(
        httpx.Client,
        TestClient(create_app(settings=settings, session_factory=session_factory)),
    )
    login = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "limit-tester", "password": "fixture-password"},
    )
    headers = {"Authorization": f"Bearer {login.json()['data']['token']}"}
    conversation = client.post(
        PATH,
        json={"knowledge_base_id": "default", "client_conversation_id": "limit"},
        headers=headers,
    ).json()["data"]
    turns = f"{PATH}/{conversation['id']}/turns"
    first_body = {
        "client_turn_id": "first",
        "question": "维护窗口是什么时候？",
        "expected_previous_turn_id": None,
    }
    first = client.post(turns, headers=headers, json=first_body)
    assert first.status_code == 201, first.text
    assert client.post(turns, headers=headers, json=first_body).status_code == 200
    limited = client.post(
        turns,
        headers=headers,
        json={
            **first_body,
            "client_turn_id": "limited",
            "expected_previous_turn_id": first.json()["data"]["id"],
        },
    )
    assert limited.status_code == 429, limited.text
    assert limited.json()["code"] == 42901
    assert len(client.get(turns, headers=headers).json()["data"]["items"]) == 1


def test_history_cloud_probes_use_shared_deadline_and_deduplicate(
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from threading import Barrier
    from time import monotonic

    from rag_anchor.api.exceptions import DocumentImportError
    from rag_anchor.evaluation.datasets import AccessProof, Annotation, EvaluationAccess

    reached = Barrier(2, timeout=3)
    remote = AccessProof("fixture-binding", "fixture-scope", 1)
    visible = Annotation("fixture-visible", "fixture-revision-1", "fixture-content-1")
    revoked = Annotation("fixture-revoked", "fixture-revision-2", "fixture-content-2")
    access = EvaluationAccess(session_factory, migrated_database)

    def proof(*_args: object) -> AccessProof:
        return remote

    def probe(
        reference: Annotation, _proof: AccessProof, *, total_seconds: float
    ) -> None:
        assert 0 < total_seconds <= 5
        reached.wait()
        if reference == revoked:
            raise DocumentImportError("source_access_revoked", 403)

    monkeypatch.setattr(access, "proof", proof)
    monkeypatch.setattr(access, "probe", probe)
    assert access.prepare_readable(
        "default",
        (visible, visible, revoked),
        deadline=monotonic() + 5,
        probe_workers=2,
    ) == {visible: remote}
