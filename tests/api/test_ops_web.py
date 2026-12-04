"""Tests for the M3 hosted ops status page."""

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


def test_ops_page_is_served() -> None:
    client = _client()
    response = client.get("/ops")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "RAGAnchor Ops" in response.text
    assert 'src="/assets/ops.js"' in response.text
    assert 'id="worker-list"' in response.text
    assert 'id="job-list"' in response.text
    assert 'id="sync-list"' in response.text
    # Shell may be anonymous; no embedded task/sync payloads.
    assert "recent_jobs" not in response.text
    assert "<script>" not in response.text.replace(
        '<script src="/assets/ops.js" defer></script>', ""
    )


def test_ops_assets_and_csp() -> None:
    client = _client()
    for path in ("/ops", "/assets/ops.js", "/assets/ops.css"):
        response = client.get(path)
        assert response.status_code == 200
        csp = response.headers.get("content-security-policy")
        assert csp is not None
        assert "default-src 'self'" in csp
        assert "unsafe-inline" not in csp


def test_ops_html_has_no_inline_handlers() -> None:
    html = (WEB_DIR / "ops.html").read_text(encoding="utf-8")
    assert "onclick=" not in html
    assert "onsubmit=" not in html
    assert "<script>" not in html
    assert 'src="/assets/ops.js"' in html


def test_ops_js_avoids_inner_html_and_local_storage() -> None:
    source = (WEB_DIR / "ops.js").read_text(encoding="utf-8")
    assert "innerHTML" not in source
    assert "localStorage" not in source
    assert "sessionStorage" in source
    assert "textContent" in source
    assert "/api/v1/admin/ops/status" in source
    assert "ready=" in source
    assert "String(ready.status" in source
    # Unauthenticated shell must not fabricate ops payloads client-side.
    assert "db_ok=" not in source.split("loadOpsStatus")[0]
