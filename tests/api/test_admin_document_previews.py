"""HTTP contract tests for admin document preview upload and commit APIs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any, Protocol, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from rag_anchor.app import create_app
from rag_anchor.config import Settings, get_settings
from rag_anchor.db.models import DocumentPreview, DocumentSourceContent
from rag_anchor.db.session import create_engine, create_session_factory
from rag_anchor.documents.parsers import content_hash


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
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> ResponseLike: ...

    def patch(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> ResponseLike: ...

    def delete(
        self, url: str, headers: dict[str, str] | None = None
    ) -> ResponseLike: ...


def _make_client(settings: Settings | None = None) -> tuple[ClientLike, Settings]:
    resolved = settings or get_settings()
    factory = create_session_factory(engine=create_engine(resolved), settings=resolved)
    session = factory()
    try:
        session.execute(text("DELETE FROM document_previews"))
        session.execute(text("DELETE FROM document_source_contents"))
        session.execute(text("DELETE FROM admin_tokens"))
        session.execute(text("DELETE FROM admins"))
        session.commit()
    finally:
        session.close()
    app = create_app(settings=resolved, session_factory=factory)
    return cast(ClientLike, TestClient(app)), resolved


@pytest.fixture()
def client() -> ClientLike:
    client, _ = _make_client()
    return client


def _bootstrap(client: ClientLike) -> str:
    username = f"admin-{uuid4().hex[:8]}"
    password = "local-admin-pass-1"
    response = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200, response.json()
    return cast(str, response.json()["data"]["token"])


def _bootstrap_second(client: ClientLike) -> str:
    # Second admin via direct insert + login is hard without create-admin API;
    # bootstrap only works once. Use login after seeding second admin.
    settings = get_settings()
    factory = create_session_factory(engine=create_engine(settings), settings=settings)
    from rag_anchor.auth.passwords import hash_password
    from rag_anchor.db.models import Admin

    username = f"admin2-{uuid4().hex[:8]}"
    password = "local-admin-pass-2"
    session = factory()
    try:
        session.add(
            Admin(
                id=str(uuid4()),
                username=username,
                password_hash=hash_password(password),
            )
        )
        session.commit()
    finally:
        session.close()
    response = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200, response.json()
    return cast(str, response.json()["data"]["token"])


def _ensure_kb(client: ClientLike, headers: dict[str, str]) -> str:
    kb_name = f"Name kb-{uuid4().hex[:8]}"
    created = client.post(
        "/api/v1/admin/knowledge-bases",
        headers=headers,
        json={"name": kb_name},
    )
    assert created.status_code == 200, created.json()
    return cast(str, created.json()["data"]["id"])


def _upload(
    client: ClientLike,
    headers: dict[str, str],
    *,
    kb_id: str,
    filename: str = "note.md",
    content: bytes = b"# Hello\n\npreview body\n",
    extra_form: dict[str, Any] | None = None,
) -> ResponseLike:
    form: dict[str, Any] = {"knowledge_base_id": kb_id}
    if extra_form:
        form.update(extra_form)
    return client.post(
        "/api/v1/admin/document-previews",
        headers=headers,
        data=form,
        files={"file": (filename, BytesIO(content), "text/markdown")},
    )


def test_preview_requires_auth(client: ClientLike) -> None:
    response = client.post("/api/v1/admin/document-previews")
    assert response.status_code == 401
    assert response.json()["code"] == 40101


def test_preview_and_commit_success_returns_200(client: ClientLike) -> None:
    token = _bootstrap(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _ensure_kb(client, headers)
    raw = b"# Title From Heading\n\nBody paragraph one.\n\nBody paragraph two.\n"
    created = _upload(client, headers, kb_id=kb_id, content=raw)
    assert created.status_code == 200, created.json()
    envelope = created.json()
    assert envelope["code"] == 10000
    assert envelope["msg"] == "success"
    data = envelope["data"]
    assert data["preview_id"]
    assert data["expires_at"]
    assert data["filename"] == "note.md"
    assert data["content_hash"] == content_hash(raw.decode("utf-8"))
    assert data["chunk_count"] >= 1
    assert data["token_count"] >= 1
    assert isinstance(data["warnings"], list)
    assert isinstance(data["chunks"], list)
    assert data["chunks"][0]["position"] == 0
    assert "content" in data["chunks"][0]
    assert "token_count" in data["chunks"][0]
    assert "heading_path" in data["chunks"][0]
    assert "structure_type" in data["chunks"][0]
    assert "chunk_config" in data
    assert "chunk_config_hash" in data
    assert data["title"]

    commit = client.post(
        f"/api/v1/admin/document-previews/{data['preview_id']}/commit",
        headers=headers,
        json={
            "content_hash": data["content_hash"],
            "chunk_config_hash": data["chunk_config_hash"],
        },
    )
    assert commit.status_code == 200, commit.json()
    committed = commit.json()["data"]
    assert committed["document_id"]
    assert committed["revision_id"]
    assert committed["source_type"] == "upload"
    assert committed["external_id"]
    assert committed["status"] == "ready"
    assert committed["chunk_count"] >= 1
    assert committed["content_hash"] == data["content_hash"]
    assert committed["chunk_config_hash"] == data["chunk_config_hash"]
    # Commit must not create a job / return 202.
    assert "job_id" not in committed


def test_rejects_unsupported_empty_and_oversized() -> None:
    base = get_settings()
    settings = Settings(
        database_url=base.database_url,
        default_knowledge_base_id=base.default_knowledge_base_id,
        preview_max_bytes=32,
        preview_ttl_seconds=3600,
    )
    client, _ = _make_client(settings)
    token = _bootstrap(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _ensure_kb(client, headers)

    bad_ext = _upload(
        client,
        headers,
        kb_id=kb_id,
        filename="photo.pdf",
        content=b"%PDF-1.4 fake",
    )
    assert bad_ext.status_code == 422, bad_ext.json()

    empty = _upload(client, headers, kb_id=kb_id, filename="empty.md", content=b"")
    assert empty.status_code == 422, empty.json()

    oversized = _upload(
        client,
        headers,
        kb_id=kb_id,
        filename="big.md",
        content=b"x" * 33,
    )
    assert oversized.status_code == 422, oversized.json()


def test_wrong_owner_cannot_see_or_commit_preview(client: ClientLike) -> None:
    token_a = _bootstrap(client)
    headers_a = {"Authorization": f"Bearer {token_a}"}
    kb_id = _ensure_kb(client, headers_a)
    created = _upload(client, headers_a, kb_id=kb_id)
    assert created.status_code == 200, created.json()
    preview_id = created.json()["data"]["preview_id"]
    content_hash_value = created.json()["data"]["content_hash"]
    config_hash = created.json()["data"]["chunk_config_hash"]

    token_b = _bootstrap_second(client)
    headers_b = {"Authorization": f"Bearer {token_b}"}

    patched = client.patch(
        f"/api/v1/admin/document-previews/{preview_id}",
        headers=headers_b,
        json={
            "target_tokens": 256,
            "overlap_tokens": 32,
            "min_tokens": 40,
            "max_tokens": 400,
            "strategy": "structure",
        },
    )
    assert patched.status_code == 404

    committed = client.post(
        f"/api/v1/admin/document-previews/{preview_id}/commit",
        headers=headers_b,
        json={
            "content_hash": content_hash_value,
            "chunk_config_hash": config_hash,
        },
    )
    assert committed.status_code == 404

    deleted = client.delete(
        f"/api/v1/admin/document-previews/{preview_id}",
        headers=headers_b,
    )
    assert deleted.status_code == 404


def test_config_update_reparses_without_client_chunk_text(client: ClientLike) -> None:
    token = _bootstrap(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _ensure_kb(client, headers)
    created = _upload(
        client,
        headers,
        kb_id=kb_id,
        content=b"# Tune\n\n" + (b"word " * 200),
    )
    assert created.status_code == 200, created.json()
    preview = created.json()["data"]
    original_hash = preview["chunk_config_hash"]

    updated = client.patch(
        f"/api/v1/admin/document-previews/{preview['preview_id']}",
        headers=headers,
        json={
            "target_tokens": 128,
            "overlap_tokens": 16,
            "min_tokens": 20,
            "max_tokens": 200,
            "strategy": "structure",
        },
    )
    assert updated.status_code == 200, updated.json()
    data = updated.json()["data"]
    assert data["preview_id"] == preview["preview_id"]
    assert data["content_hash"] == preview["content_hash"]
    assert data["chunk_config_hash"] != original_hash
    assert data["chunk_config"]["target_tokens"] == 128
    assert isinstance(data["chunks"], list)
    assert data["chunk_count"] == len(data["chunks"])


def test_expired_and_replay_commit_return_conflict(client: ClientLike) -> None:
    token = _bootstrap(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _ensure_kb(client, headers)
    created = _upload(client, headers, kb_id=kb_id)
    assert created.status_code == 200, created.json()
    preview = created.json()["data"]

    committed = client.post(
        f"/api/v1/admin/document-previews/{preview['preview_id']}/commit",
        headers=headers,
        json={
            "content_hash": preview["content_hash"],
            "chunk_config_hash": preview["chunk_config_hash"],
        },
    )
    assert committed.status_code == 200, committed.json()

    replay = client.post(
        f"/api/v1/admin/document-previews/{preview['preview_id']}/commit",
        headers=headers,
        json={
            "content_hash": preview["content_hash"],
            "chunk_config_hash": preview["chunk_config_hash"],
        },
    )
    assert replay.status_code == 409
    assert replay.json()["code"] == 40902
    assert "preview" in replay.json()["msg"].lower()

    # Fresh preview forced expired in DB.
    expired_upload = _upload(
        client, headers, kb_id=kb_id, filename="old.md", content=b"# Old\n\nbody\n"
    )
    assert expired_upload.status_code == 200, expired_upload.json()
    expired = expired_upload.json()["data"]
    settings = get_settings()
    factory = create_session_factory(engine=create_engine(settings), settings=settings)
    session: Session = factory()
    try:
        row = session.get(DocumentPreview, expired["preview_id"])
        assert row is not None
        row.expires_at = datetime.now(UTC) - timedelta(minutes=5)
        session.commit()
    finally:
        session.close()

    expired_commit = client.post(
        f"/api/v1/admin/document-previews/{expired['preview_id']}/commit",
        headers=headers,
        json={
            "content_hash": expired["content_hash"],
            "chunk_config_hash": expired["chunk_config_hash"],
        },
    )
    assert expired_commit.status_code == 409
    assert expired_commit.json()["code"] == 40902


def test_commit_persists_exact_source_content(client: ClientLike) -> None:
    token = _bootstrap(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _ensure_kb(client, headers)
    exact = "  pad\r\n行尾空格  \r\n"
    created = _upload(
        client,
        headers,
        kb_id=kb_id,
        filename="exact.txt",
        content=exact.encode("utf-8"),
    )
    assert created.status_code == 200, created.json()
    preview = created.json()["data"]
    committed = client.post(
        f"/api/v1/admin/document-previews/{preview['preview_id']}/commit",
        headers=headers,
        json={
            "content_hash": preview["content_hash"],
            "chunk_config_hash": preview["chunk_config_hash"],
        },
    )
    assert committed.status_code == 200, committed.json()
    document_id = committed.json()["data"]["document_id"]

    settings = get_settings()
    factory = create_session_factory(engine=create_engine(settings), settings=settings)
    session = factory()
    try:
        row = session.get(DocumentSourceContent, document_id)
        assert row is not None
        assert row.content == exact
        assert row.content.encode("utf-8") == exact.encode("utf-8")
        assert row.encoding == "utf-8"
    finally:
        session.close()


def test_delete_preview_then_conflict_or_missing(client: ClientLike) -> None:
    token = _bootstrap(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _ensure_kb(client, headers)
    created = _upload(client, headers, kb_id=kb_id)
    assert created.status_code == 200, created.json()
    preview_id = created.json()["data"]["preview_id"]
    content_hash_value = created.json()["data"]["content_hash"]
    config_hash = created.json()["data"]["chunk_config_hash"]

    deleted = client.delete(
        f"/api/v1/admin/document-previews/{preview_id}",
        headers=headers,
    )
    assert deleted.status_code == 200, deleted.json()

    again = client.post(
        f"/api/v1/admin/document-previews/{preview_id}/commit",
        headers=headers,
        json={
            "content_hash": content_hash_value,
            "chunk_config_hash": config_hash,
        },
    )
    assert again.status_code == 409
    assert again.json()["code"] == 40902


def test_multipart_dependency_and_route_registered(client: ClientLike) -> None:
    import importlib.util

    assert importlib.util.find_spec("multipart") is not None
    # Route must be registered (even unauthenticated probe hits auth, not 404).
    response = client.post("/api/v1/admin/document-previews")
    assert response.status_code == 401


def test_patch_after_expiry_returns_409_not_404(client: ClientLike) -> None:
    """Owned expired preview must conflict on rebuild paths, not vanish as 404."""

    token = _bootstrap(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _ensure_kb(client, headers)
    created = _upload(client, headers, kb_id=kb_id)
    assert created.status_code == 200, created.json()
    preview_id = created.json()["data"]["preview_id"]

    settings = get_settings()
    factory = create_session_factory(engine=create_engine(settings), settings=settings)
    session = factory()
    try:
        row = session.get(DocumentPreview, preview_id)
        assert row is not None
        # Leave the row present but expired so delete_expired would hard-delete it.
        row.expires_at = datetime.now(UTC) - timedelta(seconds=5)
        session.commit()
    finally:
        session.close()

    updated = client.patch(
        f"/api/v1/admin/document-previews/{preview_id}",
        headers=headers,
        json={
            "target_tokens": 128,
            "overlap_tokens": 16,
            "min_tokens": 20,
            "max_tokens": 200,
            "strategy": "structure",
        },
    )
    assert updated.status_code == 409, updated.json()
    assert updated.json()["code"] == 40902


def test_patch_near_expiry_rebuild_returns_409_not_404(
    client: ClientLike, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Successful update_config must not 404 when rebuild races past expires_at."""

    token = _bootstrap(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _ensure_kb(client, headers)
    created = _upload(client, headers, kb_id=kb_id)
    assert created.status_code == 200, created.json()
    preview_id = created.json()["data"]["preview_id"]

    settings = get_settings()
    factory = create_session_factory(engine=create_engine(settings), settings=settings)
    session = factory()
    try:
        row = session.get(DocumentPreview, preview_id)
        assert row is not None
        # Anchor expiry; clock will cross it between ensure_pending and rebuild.
        row.expires_at = datetime(2030, 1, 1, 12, 0, 0, tzinfo=UTC)
        session.commit()
    finally:
        session.close()

    clock = {"now": datetime(2030, 1, 1, 11, 59, 59, tzinfo=UTC)}

    def fake_now() -> datetime:
        return clock["now"]

    monkeypatch.setattr("rag_anchor.uploads.service._utc_now", fake_now)

    calls = {"n": 0}
    real_ensure = None

    from rag_anchor.uploads.service import PreviewService

    real_ensure = PreviewService._ensure_pending  # pyright: ignore[reportPrivateUsage]

    def ensure_and_advance(self: PreviewService, row: DocumentPreview) -> None:
        real_ensure(self, row)
        # After a successful pending check, jump past expires_at before rebuild.
        clock["now"] = datetime(2030, 1, 1, 12, 0, 1, tzinfo=UTC)
        calls["n"] += 1

    monkeypatch.setattr(PreviewService, "_ensure_pending", ensure_and_advance)  # pyright: ignore[reportPrivateUsage]

    updated = client.patch(
        f"/api/v1/admin/document-previews/{preview_id}",
        headers=headers,
        json={
            "target_tokens": 128,
            "overlap_tokens": 16,
            "min_tokens": 20,
            "max_tokens": 200,
            "strategy": "structure",
        },
    )
    assert calls["n"] >= 1
    assert updated.status_code == 409, updated.json()
    assert updated.json()["code"] == 40902


def test_create_title_and_source_url_persist_through_commit(
    client: ClientLike,
) -> None:
    token = _bootstrap(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _ensure_kb(client, headers)
    created = _upload(
        client,
        headers,
        kb_id=kb_id,
        filename="ignored-name.md",
        content=b"# Heading From Body\n\nbody\n",
        extra_form={
            "title": "Create-Time Title",
            "source_url": "https://example.test/doc",
        },
    )
    assert created.status_code == 200, created.json()
    preview = created.json()["data"]
    assert preview["title"] == "Create-Time Title"

    committed = client.post(
        f"/api/v1/admin/document-previews/{preview['preview_id']}/commit",
        headers=headers,
        json={
            "content_hash": preview["content_hash"],
            "chunk_config_hash": preview["chunk_config_hash"],
        },
    )
    assert committed.status_code == 200, committed.json()
    data = committed.json()["data"]
    assert data["title"] == "Create-Time Title"
    assert data["source_url"] == "https://example.test/doc"


def test_server_derives_media_type_ignoring_client_content_type(
    client: ClientLike,
) -> None:
    token = _bootstrap(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _ensure_kb(client, headers)
    raw = b"# Client claimed PDF\n\nbut this is markdown.\n"
    response = client.post(
        "/api/v1/admin/document-previews",
        headers=headers,
        data={"knowledge_base_id": kb_id},
        files={"file": ("note.md", BytesIO(raw), "application/pdf")},
    )
    assert response.status_code == 200, response.json()
    preview_id = response.json()["data"]["preview_id"]
    settings = get_settings()
    factory = create_session_factory(engine=create_engine(settings), settings=settings)
    session = factory()
    try:
        row = session.get(DocumentPreview, preview_id)
        assert row is not None
        assert row.media_type == "text/markdown"
    finally:
        session.close()


def test_rejects_md_named_pdf_body(client: ClientLike) -> None:
    token = _bootstrap(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _ensure_kb(client, headers)
    response = _upload(
        client,
        headers,
        kb_id=kb_id,
        filename="looks.md",
        content=b"%PDF-1.4 fake binary pretending to be markdown",
    )
    assert response.status_code == 422, response.json()


def test_rejects_txt_with_nul_bytes(client: ClientLike) -> None:
    token = _bootstrap(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _ensure_kb(client, headers)
    response = _upload(
        client,
        headers,
        kb_id=kb_id,
        filename="binary.txt",
        content=b"ok text" + bytes([0]) + b"with nul",
    )
    assert response.status_code == 422, response.json()


def test_rejects_overlong_title_and_source_url(client: ClientLike) -> None:
    from rag_anchor.api.admin import (
        PREVIEW_SOURCE_URL_MAX_LENGTH,
        PREVIEW_TITLE_MAX_LENGTH,
    )

    token = _bootstrap(client)
    headers = {"Authorization": f"Bearer {token}"}
    kb_id = _ensure_kb(client, headers)
    title_resp = _upload(
        client,
        headers,
        kb_id=kb_id,
        extra_form={"title": "T" * (PREVIEW_TITLE_MAX_LENGTH + 1)},
    )
    assert title_resp.status_code == 422, title_resp.json()
    msg = str(title_resp.json())
    assert "title" in msg.lower()

    url_resp = _upload(
        client,
        headers,
        kb_id=kb_id,
        extra_form={"source_url": "u" * (PREVIEW_SOURCE_URL_MAX_LENGTH + 1)},
    )
    assert url_resp.status_code == 422, url_resp.json()
    assert "source_url" in str(url_resp.json()).lower()
