"""HttpJsonTransport behavior with MockTransport (no real network)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from rag_anchor.providers.http_json import HttpJsonTransport, HttpJsonTransportError


def _transport(
    handler: Any,
    *,
    max_retries: int = 2,
    role: str = "embedding",
) -> HttpJsonTransport:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return HttpJsonTransport(
        endpoint="https://example.invalid/v1",
        token="super-secret-token",
        connect_timeout_seconds=5.0,
        read_timeout_seconds=30.0,
        total_timeout_seconds=35.0,
        max_retries=max_retries,
        role=role,  # type: ignore[arg-type]
        client=client,
    )


def test_post_json_200() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer super-secret-token"
        body = json.loads(request.content.decode())
        assert body["model"] == "m"
        return httpx.Response(200, json={"ok": True, "model": "m"})

    transport = _transport(handler)
    try:
        assert transport.post_json({"model": "m"}) == {"ok": True, "model": "m"}
    finally:
        transport.close()


def test_timeout_is_retryable_for_embedding() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        calls["n"] += 1
        raise httpx.ReadTimeout("slow")

    transport = _transport(handler, max_retries=2)
    try:
        with pytest.raises(HttpJsonTransportError) as excinfo:
            transport.post_json({"model": "m"})
        assert excinfo.value.error_type == "timeout"
        assert calls["n"] == 3
        assert "super-secret-token" not in str(excinfo.value)
    finally:
        transport.close()


def test_answer_does_not_retry_on_429() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        calls["n"] += 1
        return httpx.Response(429, json={"error": "rate"})

    transport = _transport(handler, max_retries=0, role="answer")
    try:
        with pytest.raises(HttpJsonTransportError) as excinfo:
            transport.post_json({"model": "m"})
        assert excinfo.value.status_code == 429
        assert calls["n"] == 1
    finally:
        transport.close()


@pytest.mark.parametrize("status", [408, 429, 500, 502])
def test_embedding_retries_transient_status(status: int) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(status, json={"error": "x"})
        return httpx.Response(200, json={"ok": True})

    transport = _transport(handler, max_retries=2)
    try:
        assert transport.post_json({"model": "m"})["ok"] is True
        assert calls["n"] == 3
    finally:
        transport.close()


@pytest.mark.parametrize("status", [401, 403, 400])
def test_non_retryable_client_errors(status: int) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        calls["n"] += 1
        return httpx.Response(status, text="nope secret-body")

    transport = _transport(handler, max_retries=2)
    try:
        with pytest.raises(HttpJsonTransportError) as excinfo:
            transport.post_json({"model": "m"})
        assert calls["n"] == 1
        assert "secret-body" not in str(excinfo.value)
        assert "super-secret-token" not in str(excinfo.value)
    finally:
        transport.close()


def test_malformed_json() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, text="{not-json")

    transport = _transport(handler, max_retries=0)
    try:
        with pytest.raises(HttpJsonTransportError) as excinfo:
            transport.post_json({"model": "m"})
        assert excinfo.value.error_type == "malformed_json"
    finally:
        transport.close()


def test_retry_log_includes_trace_id(caplog: pytest.LogCaptureFixture) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        calls["n"] += 1
        if calls["n"] < 2:
            return httpx.Response(503, json={"error": "busy"})
        return httpx.Response(200, json={"ok": True})

    transport = _transport(handler, max_retries=2)
    try:
        with caplog.at_level("INFO", logger="rag_anchor.providers.http_json"):
            transport.post_json({"model": "m", "trace_id": "corr-abc"})
        retry_records = [
            record
            for record in caplog.records
            if record.getMessage() == "http_json_retry"
        ]
        assert retry_records
        assert getattr(retry_records[0], "trace_id", None) == "corr-abc"
    finally:
        transport.close()


def test_total_timeout_enforced_across_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wall-clock total timeout must bind the whole retry loop, not one phase."""

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        raise httpx.ReadTimeout("slow")

    transport = _transport(handler, max_retries=2)
    transport.total_timeout_seconds = 0.1

    def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("rag_anchor.providers.http_json.time.sleep", _no_sleep)

    clock = {"now": 1000.0}

    def fake_mono() -> float:
        return clock["now"]

    # Advance the clock after each failed attempt so the second attempt
    # sees an exhausted total budget.
    original_post = transport.client.post  # type: ignore[union-attr]

    def advancing_post(*args: Any, **kwargs: Any) -> Any:
        try:
            return original_post(*args, **kwargs)
        finally:
            clock["now"] += 0.06

    monkeypatch.setattr("rag_anchor.providers.http_json.time.monotonic", fake_mono)
    assert transport.client is not None
    monkeypatch.setattr(transport.client, "post", advancing_post)
    try:
        with pytest.raises(HttpJsonTransportError) as excinfo:
            transport.post_json({"model": "m", "trace_id": "t1"})
        assert excinfo.value.error_type == "timeout"
        assert "total timeout" in str(excinfo.value)
    finally:
        transport.close()


def test_answer_role_forces_max_retries_zero() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(429, json={"error": "rate"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    transport = HttpJsonTransport(
        endpoint="https://example.invalid/v1",
        token="tok",
        connect_timeout_seconds=5.0,
        read_timeout_seconds=30.0,
        total_timeout_seconds=35.0,
        max_retries=5,
        role="answer",
        client=client,
    )
    try:
        assert transport.max_retries == 0
        with pytest.raises(HttpJsonTransportError):
            transport.post_json({"model": "m"})
    finally:
        transport.close()


def test_provider_budget_caps_http_timeouts_and_discards_late_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rag_anchor.providers import http_json

    now = 100.0
    monkeypatch.setattr(http_json.time, "monotonic", lambda: now)
    timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal now
        timeouts.append(request.extensions["timeout"]["read"])
        now += 2
        return httpx.Response(200, json={"ok": True})

    transport = _transport(handler, max_retries=0, role="answer")
    with (
        http_json.provider_deadline(101.0),
        pytest.raises(HttpJsonTransportError) as expired,
    ):
        transport.post_json({"model": "synthetic"})
    assert expired.value.error_type == "timeout"
    assert transport.post_json({"model": "synthetic"}) == {"ok": True}
    assert timeouts == [1.0, 30.0]
