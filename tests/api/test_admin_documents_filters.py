"""API tests for document list query/status/soft-delete filters and pagination."""

from __future__ import annotations

from typing import Any, Protocol, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from rag_anchor.app import create_app
from rag_anchor.config import get_settings
from rag_anchor.db.models import (
    Chunk,
    ChunkEmbedding,
    Document,
    DocumentRetirement,
    DocumentRevision,
    IndexVersion,
    KnowledgeBase,
)
from rag_anchor.db.session import create_engine, create_session_factory


class ResponseLike(Protocol):
    status_code: int

    def json(self) -> Any: ...


class ClientLike(Protocol):
    def get(self, url: str, headers: dict[str, str] | None = None) -> ResponseLike: ...

    def post(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> ResponseLike: ...

    def put(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> ResponseLike: ...

    def delete(
        self, url: str, headers: dict[str, str] | None = None
    ) -> ResponseLike: ...


@pytest.fixture()
def client() -> tuple[ClientLike, Any]:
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
    http = cast(
        ClientLike,
        TestClient(create_app(settings=settings, session_factory=factory)),
    )
    return http, factory


def _token(client: ClientLike) -> str:
    response = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": f"admin-{uuid4().hex[:8]}", "password": "local-admin-pass-1"},
    )
    assert response.status_code == 200, response.json()
    return cast(str, response.json()["data"]["token"])


def _seed_docs(factory: Any, kb_id: str) -> dict[str, str]:
    """Create docs covering active, empty-status, soft-deleted, failed cases."""

    ids = {
        "active": f"doc-active-{uuid4().hex[:6]}",
        "empty": f"doc-empty-{uuid4().hex[:6]}",
        "soft": f"doc-soft-{uuid4().hex[:6]}",
        "failed": f"doc-failed-{uuid4().hex[:6]}",
        "other": f"doc-other-{uuid4().hex[:6]}",
    }
    session = factory()
    try:
        session.add(KnowledgeBase(id=kb_id, name=f"Name {kb_id}", status="active"))
        session.flush()

        def add_doc(doc_id: str, title: str) -> None:
            session.add(
                Document(
                    id=doc_id,
                    knowledge_base_id=kb_id,
                    source_type="local",
                    external_id=f"{doc_id}.md",
                    title=title,
                    source_url=f"file://{doc_id}.md",
                    active_revision_id=None,
                )
            )

        add_doc(ids["active"], "Alpha Active Guide")
        add_doc(ids["empty"], "Beta Empty Pointer")
        add_doc(ids["soft"], "Gamma Soft Deleted")
        add_doc(ids["failed"], "Delta Failed Rev")
        add_doc(ids["other"], "Epsilon Other Title")
        session.flush()

        rev_active = f"rev-a-{uuid4().hex[:6]}"
        rev_failed = f"rev-f-{uuid4().hex[:6]}"
        rev_soft = f"rev-s-{uuid4().hex[:6]}"
        session.add(
            DocumentRevision(
                id=rev_active,
                document_id=ids["active"],
                content_hash="h-a",
                chunk_config_hash="cfg",
                status="active",
            )
        )
        session.add(
            DocumentRevision(
                id=rev_failed,
                document_id=ids["failed"],
                content_hash="h-f",
                chunk_config_hash="cfg",
                status="failed",
            )
        )
        session.add(
            DocumentRevision(
                id=rev_soft,
                document_id=ids["soft"],
                content_hash="h-s",
                chunk_config_hash="cfg",
                status="purged",
            )
        )
        # empty: no revisions, no active pointer
        session.flush()
        for doc_id, rev_id in (
            (ids["active"], rev_active),
            (ids["failed"], rev_failed),
        ):
            doc = session.get(Document, doc_id)
            assert doc is not None
            doc.active_revision_id = rev_id
        # soft-deleted: all revisions purged, no active pointer
        # (matches soft_delete_document)
        soft = session.get(Document, ids["soft"])
        assert soft is not None
        soft.active_revision_id = None
        session.commit()
    finally:
        session.close()
    return ids


def test_documents_list_requires_auth(client: tuple[ClientLike, Any]) -> None:
    http, _ = client
    assert (
        http.get("/api/v1/admin/knowledge-bases/default/documents").status_code == 401
    )


def test_documents_query_status_soft_delete_and_pagination(
    client: tuple[ClientLike, Any],
) -> None:
    http, factory = client
    token = _token(http)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = f"kb-docs-{uuid4().hex[:8]}"
    ids = _seed_docs(factory, kb_id)

    # Default excludes soft-deleted (all revisions purged).
    listed = http.get(
        f"/api/v1/admin/knowledge-bases/{kb_id}/documents",
        headers=headers,
    )
    assert listed.status_code == 200, listed.json()
    payload = listed.json()["data"]
    assert payload["offset"] == 0
    assert payload["limit"] == 50
    default_ids = {item["id"] for item in payload["items"]}
    assert ids["soft"] not in default_ids
    assert ids["active"] in default_ids
    assert ids["empty"] in default_ids
    assert payload["total"] == 4

    with_soft = http.get(
        f"/api/v1/admin/knowledge-bases/{kb_id}/documents?include_soft_deleted=true",
        headers=headers,
    )
    assert with_soft.status_code == 200
    soft_payload = with_soft.json()["data"]
    soft_ids = {item["id"] for item in soft_payload["items"]}
    assert ids["soft"] in soft_ids
    assert soft_payload["total"] == 5
    soft_doc = next(item for item in soft_payload["items"] if item["id"] == ids["soft"])
    assert soft_doc["active_revision_id"] is None
    assert soft_doc["active_revision_status"] is None

    # include_soft_deleted is explicit — status=empty does not imply soft-deleted.
    empty_only = http.get(
        f"/api/v1/admin/knowledge-bases/{kb_id}/documents?status=",
        headers=headers,
    )
    assert empty_only.status_code == 200
    empty_ids = {item["id"] for item in empty_only.json()["data"]["items"]}
    assert ids["empty"] in empty_ids
    assert ids["soft"] not in empty_ids  # still excluded without include_soft_deleted
    assert ids["active"] not in empty_ids

    empty_with_soft = http.get(
        f"/api/v1/admin/knowledge-bases/{kb_id}/documents?status=&include_soft_deleted=true",
        headers=headers,
    )
    assert empty_with_soft.status_code == 200
    empty_soft_ids = {item["id"] for item in empty_with_soft.json()["data"]["items"]}
    assert ids["empty"] in empty_soft_ids
    assert ids["soft"] in empty_soft_ids

    by_status = http.get(
        f"/api/v1/admin/knowledge-bases/{kb_id}/documents?status=failed",
        headers=headers,
    )
    assert by_status.status_code == 200
    assert [item["id"] for item in by_status.json()["data"]["items"]] == [ids["failed"]]

    by_query = http.get(
        f"/api/v1/admin/knowledge-bases/{kb_id}/documents?query=Alpha",
        headers=headers,
    )
    assert by_query.status_code == 200
    assert [item["id"] for item in by_query.json()["data"]["items"]] == [ids["active"]]

    page = http.get(
        f"/api/v1/admin/knowledge-bases/{kb_id}/documents?offset=1&limit=2",
        headers=headers,
    )
    assert page.status_code == 200
    page_data = page.json()["data"]
    assert page_data["total"] == 4
    assert page_data["offset"] == 1
    assert page_data["limit"] == 2
    assert len(page_data["items"]) == 2


def test_documents_filters_validation_and_404(
    client: tuple[ClientLike, Any],
) -> None:
    http, _ = client
    token = _token(http)
    headers = {"Authorization": f"Bearer {token}"}
    assert (
        http.get(
            "/api/v1/admin/knowledge-bases/default/documents?offset=-1",
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        http.get(
            "/api/v1/admin/knowledge-bases/default/documents?limit=101",
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        http.get(
            "/api/v1/admin/knowledge-bases/default/documents?status=not-a-status",
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        http.get(
            "/api/v1/admin/knowledge-bases/missing-kb/documents",
            headers=headers,
        ).status_code
        == 404
    )


def test_document_reindex_summary_says_knowledge_base_wide(
    client: tuple[ClientLike, Any],
) -> None:
    http, _ = client
    schema = http.get("/openapi.json").json()
    path = "/api/v1/admin/documents/{document_id}/reindex"
    assert path in schema["paths"]
    summary = schema["paths"][path]["post"]["summary"].lower()
    assert "knowledge base" in summary or "knowledge-base" in summary


@pytest.mark.parametrize(
    "soft_delete", [False, True], ids=["deactivate", "soft-delete"]
)
def test_document_retirement_http_contract(
    client: tuple[ClientLike, Any], soft_delete: bool
) -> None:
    http, factory = client
    headers = {"Authorization": f"Bearer {_token(http)}"}
    documents = _seed_docs(factory, f"retire-{uuid4().hex[:8]}")

    def retire(
        document_id: str, authorization: dict[str, str] | None = None
    ) -> ResponseLike:
        root = f"/api/v1/admin/documents/{document_id}"
        if soft_delete:
            return http.delete(root, headers=authorization)
        return http.post(f"{root}/deactivate", headers=authorization)

    for response, status, code in (
        (retire(documents["active"]), 401, 40101),
        (retire("synthetic-missing-document", headers), 404, 40401),
        (retire(documents["empty"], headers), 409, 40902),
    ):
        assert response.status_code == status
        envelope = response.json()
        assert envelope["code"] == code
        assert envelope["trace_id"]
        assert envelope["data"] is None
        if status == 409:
            assert envelope["msg"] == "document has no revisions"

    response = retire(documents["active"], headers)
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["id"] == documents["active"]
    assert data["active_revision_id"] is None
    assert data["retirement_status"] == ("soft_deleted" if soft_delete else "inactive")


def test_document_tags_filter_before_pagination_and_update_with_conflict_check(
    client: tuple[ClientLike, Any],
) -> None:
    http, factory = client
    kb_id = f"kb-tags-{uuid4().hex[:8]}"
    ids = _seed_docs(factory, kb_id)
    headers = {"Authorization": f"Bearer {_token(http)}"}
    documents = f"/api/v1/admin/knowledge-bases/{kb_id}/documents"
    doc = f"/api/v1/admin/documents/{ids['active']}"
    payload = {"tags": ["  API  ", "版本 A"], "expected_tags": []}

    assert http.put(f"{doc}/tags", json=payload).status_code == 401
    response = http.put(f"{doc}/tags", json=payload, headers=headers)
    assert response.status_code == 200, response.json()
    assert response.json()["data"]["tags"] == ["api", "版本 a"]
    assert response.json()["data"]["active_revision_status"] == "active"
    assert http.put(f"{doc}/tags", json=payload, headers=headers).status_code == 200

    response = http.put(
        f"{doc}/tags",
        json={"tags": ["other"], "expected_tags": []},
        headers=headers,
    )
    assert response.status_code == 409
    assert response.json()["data"] == {"reason": "document_tags_changed"}
    schema = http.get("/openapi.json").json()
    schemas = schema["components"]["schemas"]
    error = schema["paths"]["/api/v1/admin/documents/{document_id}/tags"]["put"][
        "responses"
    ]["409"]["content"]["application/json"]["schema"]["$ref"]
    data_schema = schemas[error.rsplit("/", 1)[-1]]["properties"]["data"]
    assert {"$ref": "#/components/schemas/DocumentTagConflictData"} in data_schema[
        "anyOf"
    ]
    assert (
        "document_tags_changed"
        in schemas["DocumentTagConflictData"]["properties"]["reason"]["enum"]
    )
    response = http.put(
        f"{doc}/tags",
        json={"tags": ["abc", " ABC "], "expected_tags": ["api", "版本 a"]},
        headers=headers,
    )
    assert response.status_code == 422

    result = http.get(f"{documents}?tag=API&status=active&limit=1", headers=headers)
    assert result.status_code == 200, result.json()
    page = result.json()["data"]
    assert page["requested_tag"] == "API"
    assert page["applied_tag"] == "api"
    assert page["total"] == 1
    assert [item["id"] for item in page["items"]] == [ids["active"]]
    assert (
        http.get(f"{documents}?tag=ap&limit=1", headers=headers).json()["data"]["total"]
        == 0
    )
    assert (
        http.get(f"{documents}?tag=api&published_only=true", headers=headers).json()[
            "data"
        ]["total"]
        == 0
    )

    response = http.put(
        f"{doc}/tags",
        json={"tags": [], "expected_tags": ["api", "版本 a"]},
        headers=headers,
    )
    assert response.status_code == 200
    detail = http.get(doc, headers=headers).json()["data"]
    assert detail["document"]["tags"] == []
    assert (
        http.get(f"{documents}?tag=api", headers=headers).json()["data"]["total"] == 0
    )


def test_published_tag_filter_requires_current_embedding_and_excludes_retired(
    client: tuple[ClientLike, Any],
) -> None:
    http, factory = client
    kb_id = f"published-tags-{uuid4().hex[:8]}"
    ids = _seed_docs(factory, kb_id)

    with factory.begin() as session:
        index = IndexVersion(
            id=kb_id + "-index",
            knowledge_base_id=kb_id,
            embedding_version="fixture",
            model_key="fixture",
            chunk_config_hash="fixture",
            status="active",
        )
        session.add(index)
        session.flush()
        session.get_one(KnowledgeBase, kb_id).active_index_version_id = index.id
        for mark in ("active", "other", "failed"):
            doc = session.get_one(Document, ids[mark])
            revision = doc.active_revision_id
            if revision is None:
                revision = doc.id + "-revision"
                session.add(
                    DocumentRevision(
                        id=revision,
                        document_id=doc.id,
                        content_hash="fixture",
                        chunk_config_hash="fixture",
                        status="active",
                    )
                )
                session.flush()
                doc.active_revision_id = revision
            session.get_one(DocumentRevision, revision).status = "active"
            doc.tags = ["policy"]
            chunk = Chunk(
                id=doc.id + "-chunk",
                revision_id=revision,
                position=0,
                token_count=3,
                text="Synthetic policy excerpt",
            )
            session.add(chunk)
            session.flush()
            if mark != "other":
                session.add(
                    ChunkEmbedding(
                        id=chunk.id + "-embedding",
                        chunk_id=chunk.id,
                        index_version_id=index.id,
                        embedding_version="fixture",
                        model_key="fixture",
                        dimensions=2,
                        vector=[1.0, 0.0],
                    )
                )
            if mark == "failed":
                session.add(DocumentRetirement(document_id=doc.id))

    headers = {"Authorization": f"Bearer {_token(http)}"}
    base = f"/api/v1/admin/knowledge-bases/{kb_id}/documents?tag=policy&limit=1"
    result = http.get(base, headers=headers).json()["data"]
    assert result["total"] == 3
    response = http.get(base + "&published_only=true", headers=headers)
    assert response.status_code == 200
    page = response.json()["data"]
    assert page["total"] == 1
    assert [item["id"] for item in page["items"]] == [ids["active"]]
