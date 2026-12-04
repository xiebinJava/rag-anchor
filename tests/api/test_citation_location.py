"""The admin citation endpoint locates a chunk in its original revision."""

from __future__ import annotations

from typing import Protocol, cast

import httpx
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from rag_anchor.app import create_app
from rag_anchor.config import Settings
from rag_anchor.db.models import Chunk, Document, DocumentRevision, KnowledgeBase


class Client(Protocol):
    def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> httpx.Response: ...

    def post(self, url: str, *, json: dict[str, str]) -> httpx.Response: ...


_ROOT = "/api/v1/admin/knowledge-bases"


def _seed_document(db: Session, *, source_type: str = "upload") -> None:
    db.add(KnowledgeBase(id="other", name="Other knowledge base"))
    doc = Document(
        id="manual",
        knowledge_base_id="default",
        source_type=source_type,
        external_id="manual-source",
        title="User manual",
    )
    db.add(doc)
    db.flush()
    db.add_all(
        [
            DocumentRevision(
                id="original-revision",
                document_id=doc.id,
                status="inactive",
                content_hash="original-content",
                chunk_config_hash="initial-config",
            ),
            DocumentRevision(
                id="current-revision",
                document_id=doc.id,
                status="active",
                content_hash="current-content",
                chunk_config_hash="initial-config",
            ),
        ]
    )
    db.flush()
    doc.active_revision_id = "current-revision"
    db.add_all(
        [
            Chunk(
                id="cited-chunk",
                revision_id="original-revision",
                position=12,
                text="Original citation.",
                token_count=3,
            ),
            Chunk(
                id="current-chunk",
                revision_id="current-revision",
                position=12,
                text="Revised text.",
                token_count=3,
            ),
        ]
    )
    db.commit()


def _admin(settings: Settings) -> tuple[Client, dict[str, str]]:
    client = cast(Client, TestClient(create_app(settings=settings)))
    response = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "citation_admin", "password": "synthetic-admin-9876"},
    )
    assert response.status_code == 200
    token = cast(str, response.json()["data"]["token"])
    return client, {"Authorization": f"Bearer {token}"}


def test_citation_opens_original_revision_and_requires_matching_scope(
    db_session: Session, migrated_database: Settings
) -> None:
    _seed_document(db_session)
    client, headers = _admin(migrated_database)
    route = f"{_ROOT}/default/documents/manual/chunks/cited-chunk"

    assert client.get(route).status_code == 401
    response = client.get(route, headers=headers)
    assert response.status_code == 200
    assert response.json()["data"] == {
        "knowledge_base_id": "default",
        "document_id": "manual",
        "revision_id": "original-revision",
        "chunk_id": "cited-chunk",
        "position": 12,
    }

    for invalid in (
        f"{_ROOT}/other/documents/manual/chunks/cited-chunk",
        f"{_ROOT}/default/documents/other/chunks/cited-chunk",
        f"{_ROOT}/default/documents/manual/chunks/missing-chunk",
    ):
        assert client.get(invalid, headers=headers).status_code == 404

    original = db_session.get(DocumentRevision, "original-revision")
    assert original is not None
    original.status = "purged"
    db_session.commit()
    assert client.get(route, headers=headers).status_code == 404


def test_citation_respects_revoked_cloud_source_access(
    db_session: Session, migrated_database: Settings
) -> None:
    _seed_document(db_session, source_type="cloud_docs")
    client, headers = _admin(migrated_database)
    response = client.get(
        f"{_ROOT}/default/documents/manual/chunks/cited-chunk", headers=headers
    )
    assert response.status_code == 403
    assert response.json()["data"]["reason"] == "source_access_revoked"
