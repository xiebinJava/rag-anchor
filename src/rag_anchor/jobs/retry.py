"""Retry classification and backoff for durable jobs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as SATimeoutError

from rag_anchor.embeddings.indexing import IndexingError, IndexVersionChangedError
from rag_anchor.sources.cloud_docs import CloudSourceError

_DEFAULT_BASE_SECONDS = 5
_DEFAULT_CAP_SECONDS = 300


class RetryableJobError(Exception):
    """Temporary failure; worker may requeue when attempts remain."""


class PermanentJobError(Exception):
    """Non-retryable job failure (validation, missing resource, fail-closed)."""


def is_retryable(exc: BaseException) -> bool:
    """Return True when the failure class is considered temporary."""

    if isinstance(exc, CloudSourceError):
        return exc.reason in ("source_unavailable", "source_changed")
    if isinstance(exc, PermanentJobError):
        return False
    if isinstance(exc, IndexVersionChangedError):
        return True
    if isinstance(exc, IndexingError):
        return False
    if isinstance(exc, RetryableJobError):
        return True
    if isinstance(exc, (TimeoutError, ConnectionError, BrokenPipeError)):
        return True
    if isinstance(exc, (OperationalError, SATimeoutError)):
        return True
    return False


def should_retry(exc: BaseException, *, attempt: int, max_attempts: int) -> bool:
    """Whether the job should return to pending after this failure."""

    if attempt >= max_attempts:
        return False
    return is_retryable(exc)


def compute_run_after(
    attempt: int,
    *,
    now: datetime | None = None,
    base_seconds: int = _DEFAULT_BASE_SECONDS,
    cap_seconds: int = _DEFAULT_CAP_SECONDS,
) -> datetime:
    """Exponential backoff: base * 2^(attempt-1), capped."""

    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    current = now or datetime.now(UTC)
    delay = min(cap_seconds, base_seconds * (2 ** (attempt - 1)))
    return current + timedelta(seconds=delay)
