"""API tests for KB detail, chunk-config, and RevisionData config fields."""

from __future__ import annotations

from typing import Any, Protocol, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from rag_anchor.app import create_app
from rag_anchor.config import get_settings
from rag_anchor.db.models import Document, DocumentRevision
from rag_anchor.db.session import create_engine, create_session_factory
from rag_anchor.documents.chunk_config import ChunkConfig


class ResponseLike(Protocol):
    status_code: int

    def json(self) -> Any: ...


class ClientLike(Protocol):
    def get(self, url: str, headers: dict[str, str] | None = None) -> ResponseLike: ...

    def put(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> ResponseLike: ...

    def post(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> ResponseLike: ...


@pytest.fixture()
def client() -> ClientLike:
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
    return cast(
        ClientLike,
        TestClient(create_app(settings=settings, session_factory=factory)),
    )


def _token(client: ClientLike) -> str:
    response = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": f"admin-{uuid4().hex[:8]}", "password": "local-admin-pass-1"},
    )
    assert response.status_code == 200, response.json()
    return cast(str, response.json()["data"]["token"])


def _create_kb(client: ClientLike, headers: dict[str, str]) -> str:
    kb_name = f"Name kb-ext-{uuid4().hex[:8]}"
    created = client.post(
        "/api/v1/admin/knowledge-bases",
        headers=headers,
        json={"name": kb_name},
    )
    assert created.status_code == 200, created.json()
    return cast(str, created.json()["data"]["id"])


def test_get_knowledge_base_requires_auth(client: ClientLike) -> None:
    assert client.get("/api/v1/admin/knowledge-bases/missing").status_code == 401


def test_get_knowledge_base_404_and_detail(client: ClientLike) -> None:
    token = _token(client)
    headers = {"Authorization": f"Bearer {token}"}
    missing = client.get(
        "/api/v1/admin/knowledge-bases/does-not-exist",
        headers=headers,
    )
    assert missing.status_code == 404

    kb_id = _create_kb(client, headers)
    detail = client.get(f"/api/v1/admin/knowledge-bases/{kb_id}", headers=headers)
    assert detail.status_code == 200, detail.json()
    data = detail.json()["data"]
    assert data["id"] == kb_id
    assert data["status"] == "active"
    assert data["document_count"] == 0
    assert "name" in data
    assert "created_at" in data


@pytest.mark.parametrize(
    ("max_tokens", "exact_sizes"),
    [(700, None), (2**53 + 1, {"max_tokens": "9007199254740993"})],
)
def test_chunk_config_get_put_and_does_not_mutate_historical_revisions(
    client: ClientLike, max_tokens: int, exact_sizes: dict[str, str] | None
) -> None:
    token = _token(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _create_kb(client, headers)

    # Seed a historical revision with hash-only config (null JSON).
    settings = get_settings()
    factory = create_session_factory(engine=create_engine(settings), settings=settings)
    doc_id = f"doc-{uuid4().hex[:8]}"
    rev_id = f"rev-hist-{uuid4().hex[:8]}"
    historical_hash = "historical-chunk-hash-keep-me"
    session = factory()
    try:
        session.add(
            Document(
                id=doc_id,
                knowledge_base_id=kb_id,
                source_type="local",
                external_id=f"{doc_id}.md",
                title=f"Title {doc_id}",
                source_url=f"file://{doc_id}.md",
                active_revision_id=None,
            )
        )
        session.flush()
        session.add(
            DocumentRevision(
                id=rev_id,
                document_id=doc_id,
                content_hash=f"hash-{rev_id}",
                chunk_config_hash=historical_hash,
                chunk_config_json=None,
                status="active",
            )
        )
        session.flush()
        doc = session.get(Document, doc_id)
        assert doc is not None
        doc.active_revision_id = rev_id
        session.commit()
    finally:
        session.close()

    got = client.get(
        f"/api/v1/admin/knowledge-bases/{kb_id}/chunk-config",
        headers=headers,
    )
    assert got.status_code == 200, got.json()
    before = got.json()["data"]
    assert isinstance(before["chunk_config"], dict)
    assert before["chunk_config_hash"]
    # Hash must match the returned complete config (no mismatch).
    replay = ChunkConfig(
        target_tokens=int(before["chunk_config"]["target_tokens"]),
        overlap_tokens=int(before["chunk_config"]["overlap_tokens"]),
        min_tokens=int(before["chunk_config"]["min_tokens"]),
        max_tokens=int(before["chunk_config"]["max_tokens"]),
        strategy="structure",
    )
    assert before["chunk_config_hash"] == replay.stable_hash()

    updated = client.put(
        f"/api/v1/admin/knowledge-bases/{kb_id}/chunk-config",
        headers=headers,
        json={
            "target_tokens": 400,
            "overlap_tokens": 40,
            "min_tokens": 50,
            "max_tokens": max_tokens,
            "strategy": "structure",
        },
    )
    assert updated.status_code == 200, updated.json()
    after = updated.json()["data"]
    assert after["chunk_config"]["target_tokens"] == 400
    assert after["chunk_config"]["max_tokens"] == max_tokens
    assert after["exact_chunk_sizes"] == exact_sizes
    assert after["chunk_config_hash"] != before["chunk_config_hash"]
    assert (
        after["chunk_config_hash"]
        == ChunkConfig(
            target_tokens=400,
            overlap_tokens=40,
            min_tokens=50,
            max_tokens=max_tokens,
            strategy="structure",
        ).stable_hash()
    )
    fetched = client.get(
        f"/api/v1/admin/knowledge-bases/{kb_id}/chunk-config",
        headers=headers,
    )
    assert fetched.status_code == 200, fetched.json()
    assert fetched.json()["data"]["exact_chunk_sizes"] == exact_sizes

    # Historical revision must keep null JSON + original hash; not replayable.
    detail = client.get(f"/api/v1/admin/documents/{doc_id}", headers=headers)
    assert detail.status_code == 200, detail.json()
    revisions = detail.json()["data"]["revisions"]
    assert len(revisions) == 1
    rev = revisions[0]
    assert rev["chunk_config_hash"] == historical_hash
    assert rev["chunk_config_json"] is None
    assert rev["exact_chunk_sizes"] is None
    assert rev["config_replayable"] is False


@pytest.mark.parametrize(
    ("max_tokens", "exact_sizes"),
    [(500, None), (2**53 + 1, {"max_tokens": "9007199254740993"})],
)
def test_new_revision_exposes_replayable_config_json(
    client: ClientLike, max_tokens: int, exact_sizes: dict[str, str] | None
) -> None:
    token = _token(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _create_kb(client, headers)

    settings = get_settings()
    factory = create_session_factory(engine=create_engine(settings), settings=settings)
    config = ChunkConfig(
        target_tokens=256,
        overlap_tokens=32,
        min_tokens=40,
        max_tokens=max_tokens,
        strategy="structure",
    )
    doc_id = f"doc-new-{uuid4().hex[:8]}"
    rev_id = f"rev-new-{uuid4().hex[:8]}"
    session = factory()
    try:
        session.add(
            Document(
                id=doc_id,
                knowledge_base_id=kb_id,
                source_type="upload",
                external_id=f"{doc_id}.md",
                title=f"Title {doc_id}",
                source_url=f"upload://{doc_id}.md",
                active_revision_id=None,
            )
        )
        session.flush()
        session.add(
            DocumentRevision(
                id=rev_id,
                document_id=doc_id,
                content_hash=f"hash-{rev_id}",
                chunk_config_hash=config.stable_hash(),
                chunk_config_json=config.to_json_dict(),
                status="ready",
            )
        )
        session.flush()
        doc = session.get(Document, doc_id)
        assert doc is not None
        doc.active_revision_id = rev_id
        session.commit()
    finally:
        session.close()

    detail = client.get(f"/api/v1/admin/documents/{doc_id}", headers=headers)
    assert detail.status_code == 200, detail.json()
    rev = detail.json()["data"]["revisions"][0]
    assert rev["chunk_config_hash"] == config.stable_hash()
    assert rev["chunk_config_json"] == config.to_json_dict()
    assert rev["exact_chunk_sizes"] == exact_sizes
    assert rev["config_replayable"] is True
    # Complete JSON hash matches stored hash (no mismatch / invented compare).
    assert (
        ChunkConfig(
            target_tokens=int(rev["chunk_config_json"]["target_tokens"]),
            overlap_tokens=int(rev["chunk_config_json"]["overlap_tokens"]),
            min_tokens=int(rev["chunk_config_json"]["min_tokens"]),
            max_tokens=int(rev["chunk_config_json"]["max_tokens"]),
            strategy="structure",
        ).stable_hash()
        == rev["chunk_config_hash"]
    )


def test_chunk_config_unknown_kb_404(client: ClientLike) -> None:
    token = _token(client)
    headers = {"Authorization": f"Bearer {token}"}
    assert (
        client.get(
            "/api/v1/admin/knowledge-bases/nope/chunk-config", headers=headers
        ).status_code
        == 404
    )
    assert (
        client.put(
            "/api/v1/admin/knowledge-bases/nope/chunk-config",
            headers=headers,
            json={
                "target_tokens": 100,
                "overlap_tokens": 10,
                "min_tokens": 20,
                "max_tokens": 200,
                "strategy": "structure",
            },
        ).status_code
        == 404
    )


def test_chunk_config_validation_422(client: ClientLike) -> None:
    token = _token(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _create_kb(client, headers)
    bad = client.put(
        f"/api/v1/admin/knowledge-bases/{kb_id}/chunk-config",
        headers=headers,
        json={
            "target_tokens": 0,
            "overlap_tokens": 10,
            "min_tokens": 20,
            "max_tokens": 200,
            "strategy": "structure",
        },
    )
    assert bad.status_code == 422


def test_config_replayable_false_when_json_incomplete_or_hash_mismatched(
    client: ClientLike,
) -> None:
    token = _token(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _create_kb(client, headers)

    settings = get_settings()
    factory = create_session_factory(engine=create_engine(settings), settings=settings)
    config = ChunkConfig(
        target_tokens=256,
        overlap_tokens=32,
        min_tokens=40,
        max_tokens=2**53 + 1,
        strategy="structure",
    )
    doc_incomplete = f"doc-inc-{uuid4().hex[:8]}"
    rev_incomplete = f"rev-inc-{uuid4().hex[:8]}"
    doc_mismatch = f"doc-mm-{uuid4().hex[:8]}"
    rev_mismatch = f"rev-mm-{uuid4().hex[:8]}"
    session = factory()
    try:
        for doc_id, rev_id, json_payload, hash_value in (
            (
                doc_incomplete,
                rev_incomplete,
                {"target_tokens": 256, "strategy": "structure"},
                config.stable_hash(),
            ),
            (
                doc_mismatch,
                rev_mismatch,
                config.to_json_dict(),
                "c" * 64,
            ),
        ):
            session.add(
                Document(
                    id=doc_id,
                    knowledge_base_id=kb_id,
                    source_type="upload",
                    external_id=f"{doc_id}.md",
                    title=f"Title {doc_id}",
                    source_url=f"upload://{doc_id}.md",
                    active_revision_id=None,
                )
            )
            session.flush()
            session.add(
                DocumentRevision(
                    id=rev_id,
                    document_id=doc_id,
                    content_hash=f"hash-{rev_id}",
                    chunk_config_hash=hash_value,
                    chunk_config_json=json_payload,
                    status="ready",
                )
            )
            session.flush()
            doc = session.get(Document, doc_id)
            assert doc is not None
            doc.active_revision_id = rev_id
        session.commit()
    finally:
        session.close()

    for doc_id in (doc_incomplete, doc_mismatch):
        detail = client.get(f"/api/v1/admin/documents/{doc_id}", headers=headers)
        assert detail.status_code == 200, detail.json()
        rev = detail.json()["data"]["revisions"][0]
        assert rev["config_replayable"] is False
        assert rev["chunk_config_json"] is not None
        assert rev["exact_chunk_sizes"] is None
