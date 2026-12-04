"""Tests for the M1.5 hosted query page."""

from __future__ import annotations

from typing import Any, Protocol, cast

from fastapi.testclient import TestClient

from rag_anchor.app import WEB_DIR, build_fixture_query_service, create_app


class ResponseLike(Protocol):
    status_code: int
    headers: Any
    text: str

    def json(self) -> Any: ...


class ClientLike(Protocol):
    def get(self, url: str) -> ResponseLike: ...

    def post(self, url: str, json: dict[str, Any]) -> ResponseLike: ...


def _client() -> ClientLike:
    return cast(ClientLike, TestClient(create_app(build_fixture_query_service())))


def test_query_page_is_served_at_root() -> None:
    client = _client()
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "RAGAnchor" in response.text
    assert 'src="/assets/app.js"' in response.text
    assert "<script>" not in response.text.replace(
        '<script src="/assets/app.js" defer></script>', ""
    )


def test_web_assets_are_served() -> None:
    client = _client()
    css = client.get("/assets/styles.css")
    js = client.get("/assets/app.js")
    assert css.status_code == 200
    assert "text/css" in css.headers["content-type"]
    assert js.status_code == 200
    assert "javascript" in js.headers["content-type"]


def test_hosted_pages_send_content_security_policy() -> None:
    client = _client()
    for path in ("/", "/assets/app.js", "/assets/styles.css"):
        response = client.get(path)
        assert response.status_code == 200
        csp = response.headers.get("content-security-policy")
        assert csp is not None
        assert "default-src 'self'" in csp
        assert "unsafe-inline" not in csp


def test_page_javascript_avoids_inner_html_and_sets_safe_link_attrs() -> None:
    source = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    assert "innerHTML" not in source
    assert 'target = "_blank"' in source or 'target="_blank"' in source
    assert "noopener noreferrer" in source
    assert "textContent" in source
    assert "localStorage" not in source


def test_html_has_no_inline_event_handlers_or_scripts() -> None:
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    assert "onclick=" not in html
    assert "onsubmit=" not in html
    assert "<script>" not in html
    assert 'src="/assets/app.js"' in html


def test_query_contract_unchanged_with_hosted_ui() -> None:
    client = _client()
    response = client.post(
        "/api/v1/query",
        json={"question": "Which database does RAGAnchor use?"},
    )
    assert response.status_code == 200
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] == 10000
    assert payload["data"]["no_answer"] is False
    assert "PostgreSQL" in payload["data"]["answer"]


def test_web_packaged_files_exist() -> None:
    assert (WEB_DIR / "index.html").is_file()
    assert (WEB_DIR / "app.js").is_file()
    assert (WEB_DIR / "styles.css").is_file()
