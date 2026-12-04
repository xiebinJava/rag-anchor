"""Trace context helpers."""

from __future__ import annotations

from rag_anchor.observability.trace import (
    bind_trace_id,
    get_trace_id,
    log_extra,
    trace_scope,
)


def test_bind_and_clear_trace_id() -> None:
    bind_trace_id("t-1")
    assert get_trace_id() == "t-1"
    bind_trace_id(None)
    assert get_trace_id() is None


def test_trace_scope_generates_when_missing() -> None:
    with trace_scope("") as tid:
        assert len(tid) >= 8
        assert log_extra()["trace_id"] == tid


def test_nested_trace_scope_keeps_outer_id_for_finalize() -> None:
    """Inner execute scope must not clear the outer finalize scope."""

    with trace_scope("outer-trace") as outer:
        assert get_trace_id() == outer
        with trace_scope("outer-trace") as inner:
            assert inner == outer
            assert get_trace_id() == outer
        # After execute returns, finalize still sees the outer binding.
        assert get_trace_id() == outer
        assert log_extra(job_id="j1")["trace_id"] == outer
