"""Tests for the M2 hosted admin console."""

from __future__ import annotations

from typing import Any, Protocol, cast

from fastapi.testclient import TestClient

from rag_anchor.app import WEB_DIR, build_fixture_query_service, create_app


class ResponseLike(Protocol):
    status_code: int
    headers: Any
    text: str


class ClientLike(Protocol):
    def get(self, url: str) -> ResponseLike: ...


def _client() -> ClientLike:
    return cast(ClientLike, TestClient(create_app(build_fixture_query_service())))


def test_admin_page_is_served() -> None:
    client = _client()
    response = client.get("/admin")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "RAGAnchor Admin" in response.text
    assert 'src="/assets/admin.js"' in response.text
    assert 'id="chunk-list"' in response.text
    assert "knowledge-bases" not in response.text
    assert "<script>" not in response.text.replace(
        '<script src="/assets/admin.js" defer></script>', ""
    )


def test_admin_assets_and_csp() -> None:
    client = _client()
    for path in ("/admin", "/assets/admin.js", "/assets/admin.css"):
        response = client.get(path)
        assert response.status_code == 200
        csp = response.headers.get("content-security-policy")
        assert csp is not None
        assert "default-src 'self'" in csp
        assert "unsafe-inline" not in csp


def test_admin_html_has_no_inline_handlers() -> None:
    html = (WEB_DIR / "admin.html").read_text(encoding="utf-8")
    assert "onclick=" not in html
    assert "onsubmit=" not in html
    assert "<script>" not in html
    assert 'src="/assets/admin.js"' in html


def test_admin_js_avoids_inner_html_and_local_storage() -> None:
    source = (WEB_DIR / "admin.js").read_text(encoding="utf-8")
    assert "innerHTML" not in source
    assert "localStorage" not in source
    assert "sessionStorage" in source
    assert "textContent" in source


def test_admin_js_wires_chunk_viewing() -> None:
    source = (WEB_DIR / "admin.js").read_text(encoding="utf-8")
    assert "/api/v1/admin/revisions/" in source
    assert "/chunks" in source
    assert "loadDocumentDetail" in source
