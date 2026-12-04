"""ASGI body-limit middleware and gateway config artifacts for preview uploads."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import cast

import httpx
from fastapi.testclient import TestClient
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from rag_anchor.api.admin import PREVIEW_MULTIPART_BODY_OVERHEAD_BYTES
from rag_anchor.app import PreviewUploadBodyLimitMiddleware, create_app
from rag_anchor.config import Settings, get_settings


def _small_preview_settings(*, preview_max_bytes: int = 32) -> Settings:
    base = get_settings()
    return Settings(
        database_url=base.database_url,
        default_knowledge_base_id=base.default_knowledge_base_id,
        preview_max_bytes=preview_max_bytes,
        preview_ttl_seconds=3600,
    )


def test_nginx_api_gateway_snippet_enforces_client_max_body_size() -> None:
    root = Path(__file__).resolve().parents[2]
    for name, limit in (
        ("deploy/nginx-api-gateway.conf", "11m"),
        ("frontend/nginx.conf", "${RAG_ANCHOR_GATEWAY_BODY_BYTES}"),
    ):
        conf = root / name
        text = conf.read_text(encoding="utf-8")
        limits = re.findall(r"^\s*client_max_body_size\s+(\S+);", text, re.MULTILINE)
        assert limits == [limit], conf
        assert "/api/" in text
        assert "error_page 413 = @rag_anchor_api_413;" in text
        assert '"code":40001' in text
        assert '"trace_id":"$request_id"' in text


def test_middleware_rejects_oversized_content_length_with_413() -> None:
    settings = _small_preview_settings(preview_max_bytes=32)
    client = cast(httpx.Client, TestClient(create_app(settings=settings)))
    limit = 32 + PREVIEW_MULTIPART_BODY_OVERHEAD_BYTES
    response = client.post(
        "/api/v1/admin/document-previews",
        content=b"x",
        headers={
            "content-length": str(limit + 1),
            "content-type": "multipart/form-data; boundary=x",
        },
    )
    assert response.status_code == 413, response.text
    body = response.json()
    assert body["code"] == 40001
    assert "request body exceeds max size" in body["data"]["errors"][0]["msg"]


def test_middleware_allows_content_length_within_file_plus_overhead() -> None:
    settings = _small_preview_settings(preview_max_bytes=32)
    client = cast(httpx.Client, TestClient(create_app(settings=settings)))
    # Under the body limit: middleware must not 413 (auth/validation may still 401/422).
    response = client.post(
        "/api/v1/admin/document-previews",
        content=b"tiny",
        headers={
            "content-length": "4",
            "content-type": "multipart/form-data; boundary=x",
        },
    )
    assert response.status_code != 413


def _preview_scope(app: object) -> Scope:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/v1/admin/document-previews",
        "raw_path": b"/api/v1/admin/document-previews",
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"content-type", b"multipart/form-data; boundary=x"),
            (b"transfer-encoding", b"chunked"),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
        "app": app,
    }


def test_middleware_rejects_chunked_oversize_body_with_413() -> None:
    """Chunked / no Content-Length bodies must still hit the ASGI byte counter."""

    preview_max = 32
    settings = _small_preview_settings(preview_max_bytes=preview_max)
    app = create_app(settings=settings)
    limit = preview_max + PREVIEW_MULTIPART_BODY_OVERHEAD_BYTES

    # Single chunk already over the limit; omit Content-Length (chunked-style).
    oversized = b"x" * (limit + 1)
    chunks: list[Message] = [
        {"type": "http.request", "body": oversized, "more_body": False},
    ]
    index = 0

    async def receive() -> Message:
        nonlocal index
        if index >= len(chunks):
            return {"type": "http.disconnect"}
        message = chunks[index]
        index += 1
        return message

    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    async def _run() -> None:
        await app(_preview_scope(app), receive, send)

    asyncio.run(_run())

    starts = [m for m in sent if m["type"] == "http.response.start"]
    bodies = [m for m in sent if m["type"] == "http.response.body"]
    assert starts, f"no response start in {sent!r}"
    assert starts[0]["status"] == 413
    raw = b"".join(m.get("body", b"") or b"" for m in bodies)
    payload = json.loads(raw.decode("utf-8"))
    assert payload["code"] == 40001
    assert "request body exceeds max size" in payload["data"]["errors"][0]["msg"]


def test_middleware_counts_streaming_chunks_before_app_sees_overflow() -> None:
    """Multi-chunk bodies accumulate; the overflowing chunk is not forwarded."""

    preview_max = 32
    limit = preview_max + PREVIEW_MULTIPART_BODY_OVERHEAD_BYTES
    chunk_a = b"a" * (limit - 8)
    chunk_b = b"b" * 16
    assert len(chunk_a) <= limit
    assert len(chunk_a) + len(chunk_b) > limit

    forwarded: list[bytes] = []

    async def sink(scope: Scope, receive: Receive, send: Send) -> None:
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            forwarded.append(message.get("body", b"") or b"")
            if not message.get("more_body", False):
                break
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": b"ok"})

    class _App:
        state = type(
            "S",
            (),
            {"settings": _small_preview_settings(preview_max_bytes=preview_max)},
        )()

    wrapped: ASGIApp = PreviewUploadBodyLimitMiddleware(sink)
    chunks: list[Message] = [
        {"type": "http.request", "body": chunk_a, "more_body": True},
        {"type": "http.request", "body": chunk_b, "more_body": False},
    ]
    index = 0

    async def receive() -> Message:
        nonlocal index
        if index >= len(chunks):
            return {"type": "http.disconnect"}
        message = chunks[index]
        index += 1
        return message

    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    scope = _preview_scope(_App())

    async def _run() -> None:
        await wrapped(scope, receive, send)

    asyncio.run(_run())

    starts = [m for m in sent if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 413
    # Over-limit bodies never reach the app (buffered check rejects first).
    assert forwarded == []
    assert chunk_b not in forwarded
