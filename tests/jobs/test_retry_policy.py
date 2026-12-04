"""Unit tests for job retry classification and backoff."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import OperationalError

from rag_anchor.embeddings.indexing import IndexingError
from rag_anchor.jobs.retry import (
    PermanentJobError,
    RetryableJobError,
    compute_run_after,
    is_retryable,
    should_retry,
)


def test_retryable_job_error_is_retryable() -> None:
    assert is_retryable(RetryableJobError("temporary upstream")) is True


def test_permanent_and_indexing_errors_are_not_retryable() -> None:
    assert is_retryable(PermanentJobError("bad config")) is False
    assert is_retryable(IndexingError("missing revisions")) is False
    assert is_retryable(ValueError("validation")) is False


def test_operational_error_is_retryable() -> None:
    assert is_retryable(OperationalError("stmt", {}, Exception("db down"))) is True


def test_should_retry_respects_max_attempts() -> None:
    err = RetryableJobError("flaky")
    assert should_retry(err, attempt=1, max_attempts=3) is True
    assert should_retry(err, attempt=3, max_attempts=3) is False
    assert should_retry(IndexingError("nope"), attempt=1, max_attempts=3) is False


def test_backoff_doubles_and_caps() -> None:
    base = datetime(2026, 11, 4, 12, 0, 0, tzinfo=UTC)
    assert compute_run_after(1, now=base) == base + timedelta(seconds=5)
    assert compute_run_after(2, now=base) == base + timedelta(seconds=10)
    assert compute_run_after(3, now=base) == base + timedelta(seconds=20)
    assert compute_run_after(
        20, now=base, base_seconds=5, cap_seconds=300
    ) == base + timedelta(seconds=300)


def test_backoff_rejects_non_positive_attempt() -> None:
    with pytest.raises(ValueError):
        compute_run_after(0)
