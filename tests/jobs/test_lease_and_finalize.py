"""Unit tests for lease ownership checks and trace helpers (no Postgres)."""

from __future__ import annotations

from types import SimpleNamespace

from rag_anchor.jobs.lease import owns_running_job, verify_ownership_or_skip
from rag_anchor.observability.trace import get_trace_id, log_extra, trace_scope


def test_owns_running_job_requires_matching_worker() -> None:
    job = SimpleNamespace(status="running", worker_id="w1")
    assert owns_running_job(job, "w1") is True  # type: ignore[arg-type]
    assert owns_running_job(job, "w2") is False  # type: ignore[arg-type]
    job.status = "succeeded"
    assert owns_running_job(job, "w1") is False  # type: ignore[arg-type]


def test_verify_ownership_or_skip_without_worker_id() -> None:
    class _Session:
        def refresh(self, _job: object) -> None:
            return None

    job = SimpleNamespace(id="j1", status="pending", worker_id=None)
    assert verify_ownership_or_skip(_Session(), job, None, action="x") is True  # type: ignore[arg-type]


def test_verify_ownership_skips_when_worker_mismatch() -> None:
    class _Session:
        def refresh(self, _job: object) -> None:
            return None

    job = SimpleNamespace(
        id="j1", status="running", worker_id="other", cancel_requested_at=None
    )
    assert (
        verify_ownership_or_skip(_Session(), job, "me", action="finalize_success")  # type: ignore[arg-type]
        is False
    )


def test_trace_scope_and_log_extra() -> None:
    assert get_trace_id() is None
    with trace_scope("abc123") as tid:
        assert tid == "abc123"
        assert get_trace_id() == "abc123"
        assert log_extra(job_id="j1") == {"job_id": "j1", "trace_id": "abc123"}
        assert log_extra(trace_id="keep", job_id="j1")["trace_id"] == "keep"
    assert get_trace_id() is None
