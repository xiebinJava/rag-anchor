"""Process-local trace_id binding for structured job/sync logs."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from uuid import uuid4

_trace_id: ContextVar[str | None] = ContextVar("rag_anchor_trace_id", default=None)


def get_trace_id() -> str | None:
    """Return the currently bound trace_id, if any."""

    return _trace_id.get()


def bind_trace_id(trace_id: str | None) -> None:
    """Bind ``trace_id`` for the current context (None clears)."""

    _trace_id.set(trace_id)


@contextmanager
def trace_scope(trace_id: str | None) -> Generator[str, None, None]:
    """Bind ``trace_id`` for a block; generate one when omitted/empty."""

    resolved = (trace_id or "").strip() or uuid4().hex
    token = _trace_id.set(resolved)
    try:
        yield resolved
    finally:
        _trace_id.reset(token)


def log_extra(**fields: Any) -> dict[str, Any]:
    """Merge structured log fields with the bound ``trace_id`` when present."""

    out: dict[str, Any] = dict(fields)
    tid = get_trace_id()
    if tid and "trace_id" not in out:
        out["trace_id"] = tid
    return out
