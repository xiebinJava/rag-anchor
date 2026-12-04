"""Shared runtime HTTP JSON transport for Embedding/Answer providers."""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal, cast

import httpx

logger = logging.getLogger("rag_anchor.providers.http_json")

TransportRole = Literal["embedding", "answer"]
_provider_deadline: ContextVar[float | None] = ContextVar(
    "provider_deadline", default=None
)


@contextmanager
def provider_deadline(deadline: float | None) -> Generator[None, None, None]:
    previous = _provider_deadline.get()
    if deadline is None or (previous is not None and previous <= deadline):
        yield
        return
    token = _provider_deadline.set(deadline)
    try:
        yield
    finally:
        _provider_deadline.reset(token)


class HttpJsonTransportError(RuntimeError):
    """Stable transport-level failure (timeout, HTTP, auth, malformed JSON)."""

    def __init__(
        self,
        message: str,
        *,
        error_type: str,
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.status_code = status_code
        self.retryable = retryable


def _redact_secrets(text: str, token: str | None) -> str:
    redacted = text
    if token:
        redacted = redacted.replace(token, "***")
    return redacted


def _payload_trace_id(payload: dict[str, Any]) -> str | None:
    raw = payload.get("trace_id")
    return raw if isinstance(raw, str) and raw else None


@dataclass(slots=True)
class HttpJsonTransport:
    """POST JSON with Bearer auth, bounded timeouts, and optional retries."""

    endpoint: str
    token: str
    connect_timeout_seconds: float
    read_timeout_seconds: float
    total_timeout_seconds: float
    max_retries: int
    role: TransportRole
    client: httpx.Client | None = None
    _owns_client: bool = False

    def __post_init__(self) -> None:
        # Answer automatic retries stay disabled in M3.1 even if a caller
        # injects a transport constructed with max_retries > 0.
        if self.role == "answer":
            self.max_retries = 0
        if self.client is None:
            # Per-phase defaults only; wall-clock total is enforced in post_json.
            timeout = httpx.Timeout(
                connect=self.connect_timeout_seconds,
                read=self.read_timeout_seconds,
                write=self.read_timeout_seconds,
                pool=self.connect_timeout_seconds,
            )
            self.client = httpx.Client(timeout=timeout)
            self._owns_client = True

    def close(self) -> None:
        if self._owns_client and self.client is not None:
            self.client.close()

    def post_json(
        self,
        payload: dict[str, Any],
        *,
        before_request: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """POST JSON and return a parsed object; never include secrets in errors.

        ``total_timeout_seconds`` is a wall-clock budget across the whole
        attempt/retry sequence (httpx per-phase timeouts alone do not cap it).
        """

        deadline = time.monotonic() + self.total_timeout_seconds
        outer_deadline = _provider_deadline.get()
        if outer_deadline is not None:
            deadline = min(deadline, outer_deadline)
        trace_id = _payload_trace_id(payload)
        attempts = 0
        max_attempts = 1 + max(0, self.max_retries)
        last_error: HttpJsonTransportError | None = None
        while attempts < max_attempts:
            if before_request is not None:
                before_request()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HttpJsonTransportError(
                    f"{self.role} provider total timeout exceeded",
                    error_type="timeout",
                    retryable=False,
                )
            attempts += 1
            try:
                result = self._once(payload, remaining_seconds=remaining)
                if outer_deadline is not None and time.monotonic() >= deadline:
                    raise HttpJsonTransportError(
                        f"{self.role} provider total timeout exceeded",
                        error_type="timeout",
                    )
                return result
            except HttpJsonTransportError as exc:
                last_error = exc
                if not exc.retryable or attempts >= max_attempts:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise HttpJsonTransportError(
                        f"{self.role} provider total timeout exceeded",
                        error_type="timeout",
                        retryable=False,
                    ) from exc
                delay = min(2.0, 0.25 * (2 ** (attempts - 1)))
                delay *= 0.5 + random.random() * 0.5
                delay = min(delay, remaining)
                logger.info(
                    "http_json_retry",
                    extra={
                        "role": self.role,
                        "attempt": attempts,
                        "error_type": exc.error_type,
                        "status_code": exc.status_code,
                        "trace_id": trace_id,
                    },
                )
                time.sleep(delay)
        assert last_error is not None
        raise last_error

    def _request_timeout(self, remaining_seconds: float) -> httpx.Timeout:
        connect = min(self.connect_timeout_seconds, remaining_seconds)
        read = min(self.read_timeout_seconds, remaining_seconds)
        return httpx.Timeout(
            timeout=remaining_seconds,
            connect=connect,
            read=read,
            write=read,
            pool=connect,
        )

    def _once(
        self, payload: dict[str, Any], *, remaining_seconds: float
    ) -> dict[str, Any]:
        assert self.client is not None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            response = self.client.post(
                self.endpoint,
                json=payload,
                headers=headers,
                timeout=self._request_timeout(remaining_seconds),
            )
        except httpx.TimeoutException as exc:
            raise HttpJsonTransportError(
                f"{self.role} provider request timed out",
                error_type="timeout",
                retryable=True,
            ) from exc
        except httpx.TransportError as exc:
            raise HttpJsonTransportError(
                f"{self.role} provider connection failed",
                error_type="connection_error",
                retryable=True,
            ) from exc

        status = response.status_code
        if status == 200:
            try:
                body: Any = response.json()
            except ValueError as exc:
                raise HttpJsonTransportError(
                    f"{self.role} provider returned malformed JSON",
                    error_type="malformed_json",
                    status_code=status,
                    retryable=False,
                ) from exc
            if not isinstance(body, dict):
                raise HttpJsonTransportError(
                    f"{self.role} provider JSON root must be an object",
                    error_type="malformed_json",
                    status_code=status,
                    retryable=False,
                )
            return cast(dict[str, Any], body)

        retryable = status in {408, 429} or status >= 500
        if status in {401, 403}:
            error_type = "auth_error"
            retryable = False
        elif status == 408:
            error_type = "timeout"
        elif status == 429:
            error_type = "rate_limited"
        elif status >= 500:
            error_type = "upstream_5xx"
        elif 400 <= status < 500:
            error_type = "client_error"
            retryable = False
        else:
            error_type = "http_error"

        # Never attach raw response bodies (may contain source text / secrets).
        message = _redact_secrets(
            f"{self.role} provider HTTP {status} ({error_type})",
            self.token,
        )
        raise HttpJsonTransportError(
            message,
            error_type=error_type,
            status_code=status,
            retryable=retryable and self.max_retries > 0,
        )
