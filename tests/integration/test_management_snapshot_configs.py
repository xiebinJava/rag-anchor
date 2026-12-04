"""Observe snapshot configuration publication through public management APIs."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import create_app
from rag_anchor.config import Settings
from rag_anchor.jobs.worker import JobWorker

pytestmark = pytest.mark.integration
A = {
    "target_tokens": 256,
    "overlap_tokens": 32,
    "min_tokens": 40,
    "max_tokens": 400,
    "strategy": "structure",
}
B = {
    "target_tokens": 128,
    "overlap_tokens": 16,
    "min_tokens": 20,
    "max_tokens": 240,
    "strategy": "structure",
}
A_HASH = "3459646992485c75ab2c45daec96f7d99e97aca8e04daa0a1d74abe2caa174e8"
B_HASH = "3abfabdacd77a110cc8d9613d41097fa519b5fde3de5f8cd7b2095c4dce105ed"
MIXED = "set-v1:a5a138399e8338a20cc794bec17c6b38e624743794ff2eea41f8f4d569ad02dd"


@dataclass
class Management:
    client: httpx.Client = field(repr=False)
    headers: dict[str, str] = field(repr=False)
    factory: sessionmaker[Session] = field(repr=False)
    settings: Settings = field(repr=False)

    def get(self, path: str) -> dict[str, Any]:
        response = self.client.get("/api/v1/admin" + path, headers=self.headers)
        assert response.status_code == 200
        return response.json()["data"]

    def create(self) -> str:
        response = self.client.post(
            "/api/v1/admin/knowledge-bases",
            headers=self.headers,
            json={"name": "Acceptance " + uuid4().hex},
        )
        assert response.status_code == 200
        return str(response.json()["data"]["id"])

    def config(self, kb: str, values: dict[str, Any]) -> None:
        response = self.client.put(
            f"/api/v1/admin/knowledge-bases/{kb}/chunk-config",
            headers=self.headers,
            json=values,
        )
        assert response.status_code == 200

    def upload(self, kb: str, title: str) -> dict[str, Any]:
        response = self.client.post(
            "/api/v1/admin/document-previews",
            headers=self.headers,
            data={"knowledge_base_id": kb},
            files={
                "file": (
                    title + ".md",
                    (
                        "# "
                        + title
                        + "\n\nThe amber launch marker is ORBITAL_ACCEPTANCE.\n"
                    ).encode(),
                    "text/markdown",
                )
            },
        )
        assert response.status_code == 200
        preview = response.json()["data"]
        response = self.client.post(
            "/api/v1/admin/document-previews/" + preview["preview_id"] + "/commit",
            headers=self.headers,
            json={
                "title": title,
                "content_hash": preview["content_hash"],
                "chunk_config_hash": preview["chunk_config_hash"],
            },
        )
        assert response.status_code == 200
        return response.json()["data"]

    def rebuild(self, kb: str) -> dict[str, Any]:
        response = self.client.post(
            f"/api/v1/admin/knowledge-bases/{kb}/reindex", headers=self.headers
        )
        assert response.status_code == 202
        job_id = response.json()["data"]["id"]
        worker = JobWorker(
            self.factory,
            self.settings,
            "backend-acceptance-" + uuid4().hex,
            poll_interval_seconds=0.01,
        )
        assert worker.run_once()
        job = self.get("/jobs/" + job_id)
        assert job["status"] == "succeeded", job.get("error_message")
        return self.get(f"/knowledge-bases/{kb}/index-versions")["items"][0]


@pytest.fixture
def management(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> Management:
    del db_session
    settings = replace(migrated_database, jobs_sync=False, ready_check_ttl_seconds=0)
    client = cast(
        httpx.Client,
        TestClient(create_app(settings=settings, session_factory=session_factory)),
    )
    issued = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "acceptance_" + uuid4().hex[:12], "password": uuid4().hex},
    )
    assert issued.status_code == 200
    return Management(
        client,
        {"Authorization": "Bearer " + issued.json()["data"]["token"]},
        session_factory,
        settings,
    )


def test_nondefault_config_publishes(management: Management) -> None:
    kb = management.create()
    management.config(kb, A)
    uploaded = management.upload(kb, "Amber handbook")
    index = management.rebuild(kb)
    assert index["chunk_config_hash"] == A_HASH
    document = management.get("/documents/" + uploaded["document_id"])
    assert document["revisions"][0]["status"] == "active"


def test_changed_default_does_not_relabel_old_revision(management: Management) -> None:
    kb = management.create()
    management.config(kb, A)
    uploaded = management.upload(kb, "Amber handbook")
    management.rebuild(kb)
    before = management.get("/documents/" + uploaded["document_id"])
    management.config(kb, B)
    index = management.rebuild(kb)
    after = management.get("/documents/" + uploaded["document_id"])
    assert (
        after["document"]["active_revision_id"]
        == before["document"]["active_revision_id"]
    )
    assert after["revisions"][0]["chunk_config_hash"] == A_HASH
    assert index["chunk_config_hash"] == A_HASH


def test_mixed_configs_publish_without_reparse(management: Management) -> None:
    kb = management.create()
    management.config(kb, A)
    first = management.upload(kb, "Amber handbook")
    management.rebuild(kb)
    before = management.get("/documents/" + first["document_id"])
    management.config(kb, B)
    second = management.upload(kb, "Blue handbook")
    index = management.rebuild(kb)
    after = management.get("/documents/" + first["document_id"])
    other = management.get("/documents/" + second["document_id"])
    assert index["chunk_config_hash"] == MIXED
    assert (
        after["document"]["active_revision_id"]
        == before["document"]["active_revision_id"]
    )
    assert after["revisions"][0]["chunk_config_hash"] == A_HASH
    assert other["revisions"][0]["chunk_config_hash"] == B_HASH
    assert (
        after["revisions"][0]["status"] == other["revisions"][0]["status"] == "active"
    )


def test_fingerprint_stable_for_order_and_duplicates(management: Management) -> None:
    indexes: list[dict[str, Any]] = []
    for configs in ((A, B), (B, A, A)):
        kb = management.create()
        for number, config in enumerate(configs):
            management.config(kb, config)
            management.upload(kb, f"Handbook {number}")
        indexes.append(management.rebuild(kb))
    assert [index["chunk_config_hash"] for index in indexes] == [MIXED, MIXED]
    assert indexes[0]["id"] != indexes[1]["id"]


@pytest.mark.parametrize("fault", ["provider", "metadata"])
def test_failed_build_keeps_previous_active_index(
    management: Management, fault: str
) -> None:
    from collections.abc import Sequence

    from sqlalchemy import update

    from rag_anchor.db.models import Chunk
    from rag_anchor.embeddings.indexing import DefaultIndexingService, IndexingError
    from rag_anchor.embeddings.provider import EmbeddingProviderError

    kb = management.create()
    management.config(kb, A)
    first = management.upload(kb, "Stable handbook")
    published = management.rebuild(kb)
    management.config(kb, B)
    second = management.upload(kb, "Staged handbook")

    class FailingProvider:
        dimensions = 8
        model_key = "fake-hash-v1"
        embedding_version = "fake-v1"

        def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
            raise EmbeddingProviderError("controlled acceptance failure")

        def embed_query(self, text: str) -> list[float]:
            raise EmbeddingProviderError("controlled acceptance failure")

    with management.factory() as session:
        if fault == "metadata":
            session.execute(
                update(Chunk)
                .where(Chunk.revision_id == second["revision_id"])
                .values(metadata_json={"chunk_config_hash": "invalid-config"})
            )
            session.commit()
        service = DefaultIndexingService.create(
            session,
            settings=management.settings,
            provider=FailingProvider() if fault == "provider" else None,
        )
        with pytest.raises(
            EmbeddingProviderError if fault == "provider" else IndexingError
        ):
            service.build_index(kb)
        session.rollback()
    summary = management.get("/knowledge-bases/" + kb)
    assert summary["active_index_version_id"] == published["id"]
    assert (
        management.get("/documents/" + first["document_id"])["revisions"][0]["status"]
        == "active"
    )
    assert management.get("/documents/" + second["document_id"])["revisions"][0][
        "status"
    ] == ("ready" if fault == "provider" else "failed")
    result = management.client.post(
        "/api/v1/query",
        json={"knowledge_base_id": kb, "question": "ORBITAL_ACCEPTANCE", "top_k": 1},
    )
    assert result.status_code == 200
    assert result.json()["data"]["citations"][0]["document_id"] == first["document_id"]


def test_legacy_and_empty_snapshot_remain_compatible(management: Management) -> None:
    from sqlalchemy import update

    from rag_anchor.db.models import DocumentRevision

    empty = management.create()
    index = management.rebuild(empty)
    assert (
        index["chunk_config_hash"] == management.settings.chunk_config().stable_hash()
    )
    kb = management.create()
    management.config(kb, A)
    uploaded = management.upload(kb, "Legacy handbook")
    # Historical NULL JSON is a data precondition; observe results only via API.
    with management.factory() as session:
        session.execute(
            update(DocumentRevision)
            .where(DocumentRevision.id == uploaded["revision_id"])
            .values(chunk_config_json=None)
        )
        session.commit()
    published = management.rebuild(kb)
    revision = management.get("/documents/" + uploaded["document_id"])["revisions"][0]
    assert published["chunk_config_hash"] == A_HASH
    assert revision["chunk_config_json"] is None
    assert revision["config_replayable"] is False
    assert revision["status"] == "active"
