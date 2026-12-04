from __future__ import annotations

from dataclasses import replace
from typing import cast

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import create_app
from rag_anchor.config import Settings, get_settings
from rag_anchor.db.models import IndexVersion, KnowledgeBase

QUERY = "/api/v1/admin/query"
FEEDBACK = "/api/v1/admin/query-feedback"
QUESTION = "周末的值班电话是什么？"


@pytest.fixture
def feedback_client(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[httpx.Client, dict[str, str]]:
    monkeypatch.setenv("RAG_ANCHOR_QUERY_FEEDBACK_ENABLED", "1")
    monkeypatch.setenv("RAG_ANCHOR_QUERY_FEEDBACK_ACTIVE_KEY_ID", "fixture")
    monkeypatch.setenv(
        "RAG_ANCHOR_QUERY_FEEDBACK_SIGNING_KEYS",
        '{"fixture":"YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE"}',
    )
    settings = replace(get_settings(), database_url=migrated_database.database_url)
    index = IndexVersion(
        id="feedback-test-index",
        knowledge_base_id="default",
        embedding_version=settings.embedding_version,
        model_key=settings.embedding_model_key,
        chunk_config_hash=settings.chunk_config().stable_hash(),
        status="active",
    )
    db_session.add(index)
    db_session.flush()
    library = db_session.get(KnowledgeBase, "default")
    assert library is not None
    library.active_index_version_id = index.id
    db_session.commit()

    client = cast(
        httpx.Client,
        TestClient(create_app(settings=settings, session_factory=session_factory)),
    )
    login = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "fixture-admin", "password": "feedback-only-fixture"},
    )
    assert login.status_code == 200, login.text
    return client, {"Authorization": f"Bearer {login.json()['data']['token']}"}


def test_submit_feedback_for_published_empty_library(
    feedback_client: tuple[httpx.Client, dict[str, str]],
) -> None:
    client, headers = feedback_client
    response = client.post(QUERY, json={"question": QUESTION}, headers=headers)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["data"]["no_answer"]
    assert response.headers["cache-control"] == "no-store"
    trace = result["trace_id"]
    body = {
        "receipt": result["data"]["feedback_receipt"],
        "question": QUESTION,
        "answer": None,
        "no_answer": True,
        "rating": "issue",
        "categories": ["false_refusal"],
    }
    assert isinstance(body["receipt"], str) and body["receipt"]

    denied = client.put(
        f"{FEEDBACK}/{trace}",
        json={**body, "question": "篡改后的题目"},
        headers=headers,
    )
    assert denied.status_code == 409, denied.text
    assert denied.json()["data"]["reason"] == "feedback_receipt_mismatch"
    first = client.put(f"{FEEDBACK}/{trace}", json=body, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["data"]["status"] == "pending"
    second = client.put(f"{FEEDBACK}/{trace}", json=body, headers=headers)
    assert second.json()["data"]["id"] == first.json()["data"]["id"]

    recovered = client.get(FEEDBACK, params={"trace_id": trace}, headers=headers)
    assert recovered.json()["data"]["total"] == 1
    assert recovered.json()["data"]["items"][0]["id"] == first.json()["data"]["id"]
    public = client.post("/api/v1/query", json={"question": QUESTION})
    assert "feedback_receipt" not in public.json()["data"]


@pytest.mark.parametrize("scoped", [False, True])
def test_review_and_publish_feedback_as_new_dataset_version(
    feedback_client: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    scoped: bool,
) -> None:
    client, headers = feedback_client
    scope = None
    body: dict[str, object] = {"question": QUESTION}
    if scoped:
        from rag_anchor.embeddings.indexing import DefaultIndexingService

        preview = client.post(
            "/api/v1/admin/document-previews",
            headers=headers,
            data={"knowledge_base_id": "default"},
            files={
                "file": (
                    "notes.md",
                    b"# Scope\n\nOnly the maintenance window is recorded.",
                    "text/markdown",
                )
            },
        ).json()["data"]
        committed = client.post(
            f"/api/v1/admin/document-previews/{preview['preview_id']}/commit",
            headers=headers,
            json={
                "title": "Maintenance notes",
                "content_hash": preview["content_hash"],
                "chunk_config_hash": preview["chunk_config_hash"],
            },
        )
        assert committed.status_code == 200, committed.text
        assert (
            DefaultIndexingService.create(db_session, settings=get_settings())
            .build_index("default")
            .published
        )
        db_session.commit()
        scope = [committed.json()["data"]["document_id"]]
        body["document_ids"] = scope
    response = client.post(
        QUERY + ("/scoped" if scoped else ""), json=body, headers=headers
    )
    assert response.status_code == 200, response.text
    result = response.json()
    receipt = result["data"]["feedback_receipt"]
    assert receipt.startswith("v2." if scoped else "v1.")

    submitted = client.put(
        f"{FEEDBACK}/{result['trace_id']}",
        json={
            "receipt": result["data"]["feedback_receipt"],
            "question": QUESTION,
            "answer": result["data"]["answer"],
            "no_answer": result["data"]["no_answer"],
            "rating": "issue",
            "categories": ["other"],
        },
        headers=headers,
    ).json()["data"]
    reviewed = client.post(
        f"{FEEDBACK}/{submitted['id']}/review",
        json={
            "action": "create_draft",
            "expected_revision": submitted["review_revision"],
        },
        headers=headers,
    )
    assert reviewed.status_code == 200, reviewed.text
    draft = reviewed.json()["data"]
    assert draft["document_ids"] == scope
    detail = client.get(f"{FEEDBACK}/{submitted['id']}", headers=headers).json()["data"]
    assert detail["document_ids"] == scope
    assert detail["index_id"]
    existing = client.post(
        "/api/v1/admin/evaluation/datasets",
        data={"name": "回归", "source_knowledge_base_id": "default"},
        files={
            "file": (
                "test.csv",
                "题号,问题,参考答案,预期文档,原文依据,是否应无答案\n"
                "Q01,已有题目是什么,,,,是\n".encode(),
                "text/csv",
            )
        },
        headers=headers,
    )
    assert existing.status_code == 201, existing.text
    dataset = existing.json()["data"]
    path = f"/api/v1/admin/evaluation/case-drafts/{draft['id']}"
    patched = client.patch(
        path,
        json={
            "expected_revision": draft["revision"],
            "question": QUESTION,
            "expected_no_answer": True,
            "document_ids": ["different-document"],
        },
        headers=headers,
    )
    assert patched.status_code == 200, patched.text
    args = {
        "expected_draft_revision": patched.json()["data"]["revision"],
        "dataset_id": dataset["id"],
        "base_version_id": dataset["latest_version"]["id"],
    }
    published = client.post(f"{path}/publish", json=args, headers=headers)
    assert published.status_code == 200, published.text
    version_id = published.json()["data"]["version_id"]
    repeated = client.post(f"{path}/publish", json=args, headers=headers)
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["data"]["version_id"] == version_id
    versions = f"/api/v1/admin/evaluation/datasets/{dataset['id']}/versions"
    old = client.get(f"{versions}/{args['base_version_id']}/cases", headers=headers)
    new = client.get(f"{versions}/{version_id}/cases", headers=headers)
    assert old.json()["data"]["total"] == 1
    assert new.json()["data"]["total"] == 2
    assert new.json()["data"]["items"][1].get("document_ids") == scope


def test_feedback_receipt_key_rotation_and_expiry(
    feedback_client: tuple[httpx.Client, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rag_anchor import feedback_receipts
    from rag_anchor.feedback_receipts import FeedbackReceipts, InvalidFeedbackReceipt

    client, headers = feedback_client
    now = 1_800_000_000
    monkeypatch.setattr(feedback_receipts.time, "time", lambda: now)
    result = client.post(QUERY, json={"question": QUESTION}, headers=headers).json()
    receipt = result["data"]["feedback_receipt"]
    old = b"a" * 32
    new = b"b" * 32
    rotating = FeedbackReceipts({"fixture": old, "new": new}, "new")
    assert rotating.parse(receipt).trace_id == result["trace_id"]
    with pytest.raises(InvalidFeedbackReceipt):
        FeedbackReceipts({"new": new}, "new").parse(receipt)
    with pytest.raises(InvalidFeedbackReceipt):
        rotating.parse(receipt + "x")
    now += feedback_receipts.RECEIPT_TTL
    with pytest.raises(InvalidFeedbackReceipt):
        rotating.parse(receipt)


def test_expired_feedback_cleanup_removes_unpublished_draft(
    feedback_client: tuple[httpx.Client, dict[str, str]],
    session_factory: sessionmaker[Session],
) -> None:
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import select

    from rag_anchor.db.models import EvaluationCaseDraft, QueryFeedback
    from rag_anchor.feedback import purge_expired_feedback

    client, headers = feedback_client
    result = client.post(QUERY, json={"question": QUESTION}, headers=headers).json()
    submitted = client.put(
        f"{FEEDBACK}/{result['trace_id']}",
        json={
            "receipt": result["data"]["feedback_receipt"],
            "question": QUESTION,
            "answer": None,
            "no_answer": True,
            "rating": "issue",
            "categories": ["other"],
            "note": "只能短期保留的运维信息",
        },
        headers=headers,
    ).json()["data"]
    reviewed = client.post(
        f"{FEEDBACK}/{submitted['id']}/review",
        json={
            "action": "create_draft",
            "expected_revision": submitted["review_revision"],
        },
        headers=headers,
    )
    assert reviewed.status_code == 200, reviewed.text
    draft_id = reviewed.json()["data"]["id"]
    near_expiry = datetime.now(UTC) - timedelta(seconds=1)
    with session_factory.begin() as session:
        row = session.get_one(QueryFeedback, submitted["id"])
        row.expires_at = near_expiry
    assert (
        client.get(f"{FEEDBACK}/{submitted['id']}", headers=headers).status_code == 404
    )
    assert (
        client.get(
            f"/api/v1/admin/evaluation/case-drafts/{draft_id}", headers=headers
        ).status_code
        == 404
    )
    for _ in range(2):
        with session_factory.begin() as session:
            purge_expired_feedback(session, datetime.now(UTC))
    with session_factory() as session:
        assert session.scalar(select(QueryFeedback.id)) is None
        assert session.scalar(select(EvaluationCaseDraft.id)) is None


def test_feedback_publication_does_not_drop_source_authorization(
    feedback_client: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    migrated_database: Settings,
) -> None:
    from rag_anchor.db.models import (
        Chunk,
        Document,
        DocumentRevision,
        DocumentSourceContent,
    )
    from rag_anchor.embeddings.indexing import DefaultIndexingService

    settings = replace(get_settings(), database_url=migrated_database.database_url)
    client, headers = feedback_client
    text = "测试报告保留 14 天。"
    db_session.add(
        Document(
            id="feedback-manual",
            knowledge_base_id="default",
            title="测试手册",
            source_type="upload",
            external_id="feedback-manual-source",
        )
    )
    db_session.flush()
    revision = DocumentRevision(
        id="feedback-manual-rev",
        document_id="feedback-manual",
        content_hash="synthetic-feedback-manual",
        chunk_config_hash=settings.chunk_config().stable_hash(),
        status="ready",
    )
    db_session.add(revision)
    db_session.flush()
    db_session.add_all(
        [
            Chunk(
                id="feedback-manual-chunk",
                revision_id=revision.id,
                position=0,
                text=text,
                token_count=8,
            ),
            DocumentSourceContent(
                document_id=revision.document_id,
                content=text,
                content_hash=revision.content_hash,
            ),
        ]
    )
    db_session.commit()
    DefaultIndexingService.create(db_session, settings=settings).build_index("default")
    db_session.commit()

    question = "测试报告保留多久？"
    answer = client.post(QUERY, json={"question": question}, headers=headers)
    assert answer.status_code == 200, answer.text
    result = answer.json()
    answer_data = result["data"]
    assert not answer_data["no_answer"]
    assert answer_data["citations"][0]["document_id"] == "feedback-manual"
    path = f"{FEEDBACK}/{result['trace_id']}"
    body = {
        "receipt": answer_data["feedback_receipt"],
        "question": question,
        "answer": answer_data["answer"],
        "no_answer": False,
        "rating": "issue",
        "categories": ["incorrect"],
    }
    submitted = client.put(path, json=body, headers=headers)
    assert submitted.status_code == 200, submitted.text
    row = submitted.json()["data"]
    feedback_path = f"{FEEDBACK}/{row['id']}"
    visible = client.get(feedback_path, headers=headers)
    assert visible.status_code == 200, visible.text
    assert visible.json()["data"]["citations"] == [
        {
            "document_id": "feedback-manual",
            "revision_id": "feedback-manual-rev",
            "chunk_id": "feedback-manual-chunk",
        }
    ]
    reviewed = client.post(
        f"{feedback_path}/review",
        json={"action": "create_draft", "expected_revision": 1},
        headers=headers,
    )
    assert reviewed.status_code == 200, reviewed.text
    replayed = client.post(
        f"{feedback_path}/review",
        json={"action": "create_draft", "expected_revision": 1},
        headers=headers,
    )
    assert replayed.json()["data"]["id"] == reviewed.json()["data"]["id"]

    datasets = "/api/v1/admin/evaluation/datasets"
    imported = client.post(
        datasets,
        data={"name": "反馈源撤权回归", "source_knowledge_base_id": "default"},
        files={
            "file": (
                "cases.csv",
                (
                    "题号,问题,参考答案,预期文档,原文依据,是否应无答案\n"
                    "Q01,已有题目,,,,是\n"
                ).encode(),
                "text/csv",
            )
        },
        headers=headers,
    )
    assert imported.status_code == 201, imported.text
    dataset = imported.json()["data"]
    draft = reviewed.json()["data"]
    draft_path = f"/api/v1/admin/evaluation/case-drafts/{draft['id']}"
    patched = client.patch(
        draft_path,
        json={
            "expected_revision": draft["revision"],
            "question": QUESTION,
            "expected_no_answer": True,
        },
        headers=headers,
    )
    assert patched.status_code == 200, patched.text
    published = client.post(
        f"{draft_path}/publish",
        json={
            "expected_draft_revision": patched.json()["data"]["revision"],
            "dataset_id": dataset["id"],
            "base_version_id": dataset["latest_version"]["id"],
        },
        headers=headers,
    )
    assert published.status_code == 200, published.text
    version_id = published.json()["data"]["version_id"]
    cases_path = f"{datasets}/{dataset['id']}/versions/{version_id}/cases"
    before = client.get(cases_path, headers=headers).json()["data"]["items"]
    assert before[1]["expected_no_answer"] is True
    assert "access_dependencies" not in before[1]

    retired = client.post(
        "/api/v1/admin/documents/feedback-manual/deactivate", headers=headers
    )
    assert retired.status_code == 200, retired.text
    assert client.put(path, json=body, headers=headers).status_code == 404
    assert client.get(feedback_path, headers=headers).status_code == 404
    assert client.get(draft_path, headers=headers).status_code == 404
    masked = client.get(cases_path, headers=headers).json()["data"]["items"]
    assert masked[0]["case_id"] == "Q01"
    assert masked[1] == {
        "case_id": f"fb_{row['id']}",
        "status": "restricted",
        "reason": "source_unavailable",
    }


def test_draft_only_source_revocation_hides_existing_annotation(
    feedback_client: tuple[httpx.Client, dict[str, str]],
    db_session: Session,
    migrated_database: Settings,
) -> None:
    from rag_anchor.db.models import (
        Chunk,
        Document,
        DocumentRevision,
        EvaluationCaseDraft,
    )
    from rag_anchor.embeddings.indexing import DefaultIndexingService

    client, headers = feedback_client
    answer = client.post(QUERY, json={"question": QUESTION}, headers=headers).json()
    feedback = client.put(
        f"{FEEDBACK}/{answer['trace_id']}",
        json={
            "receipt": answer["data"]["feedback_receipt"],
            "question": QUESTION,
            "answer": None,
            "no_answer": True,
            "rating": "issue",
            "categories": ["other"],
        },
        headers=headers,
    ).json()["data"]

    def review() -> httpx.Response:
        return client.post(
            f"{FEEDBACK}/{feedback['id']}/review",
            json={"action": "create_draft", "expected_revision": 1},
            headers=headers,
        )

    draft = review().json()["data"]
    settings = replace(get_settings(), database_url=migrated_database.database_url)
    db_session.add(
        Document(
            id="draft-only-document",
            knowledge_base_id="default",
            title="示例文档",
            source_type="upload",
            external_id="draft-only-source",
        )
    )
    db_session.flush()
    revision = DocumentRevision(
        id="draft-only-revision",
        document_id="draft-only-document",
        content_hash="synthetic-draft-only",
        chunk_config_hash=settings.chunk_config().stable_hash(),
        status="ready",
    )
    db_session.add(revision)
    db_session.flush()
    anchor = "示例文档中受限的原文依据"
    db_session.add(
        Chunk(
            id="draft-only-chunk",
            revision_id=revision.id,
            position=0,
            text=anchor,
            token_count=12,
        )
    )
    db_session.commit()
    DefaultIndexingService.create(db_session, settings=settings).build_index("default")
    db_session.commit()

    path = f"/api/v1/admin/evaluation/case-drafts/{draft['id']}"
    saved = client.patch(
        path,
        json={
            "expected_revision": draft["revision"],
            "question": QUESTION,
            "reference": anchor,
            "evidence": [{"expected_document": "示例文档", "evidence_anchor": anchor}],
        },
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    assert client.get(path, headers=headers).json()["data"]["reference"] == anchor
    assert review().json()["data"]["reference"] == anchor

    legacy = db_session.get_one(EvaluationCaseDraft, draft["id"])
    legacy.content = {
        key: value for key, value in legacy.content.items() if key != "annotation_refs"
    }
    db_session.commit()
    hidden = client.get(path, headers=headers)
    assert hidden.is_success, hidden.text
    redacted = hidden.json()["data"]
    assert redacted["requires_reannotation"] and not redacted["evidence"]
    assert anchor not in hidden.text
    restored = client.patch(
        path,
        json={
            "expected_revision": redacted["revision"],
            "question": QUESTION,
            "reference": anchor,
            "evidence": [{"expected_document": "示例文档", "evidence_anchor": anchor}],
        },
        headers=headers,
    )
    assert restored.is_success, restored.text
    assert not restored.json()["data"]["requires_reannotation"]
    assert client.post(
        "/api/v1/admin/documents/draft-only-document/deactivate", headers=headers
    ).is_success

    for response in (client.get(path, headers=headers), review()):
        assert response.status_code == 404, response.text
        assert anchor not in response.text
    assert client.get(f"{FEEDBACK}/{feedback['id']}", headers=headers).is_success
