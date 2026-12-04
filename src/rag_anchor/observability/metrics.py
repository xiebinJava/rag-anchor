"""In-process counters for jobs, sync, and query rate limiting."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from threading import Lock

_LOCK = Lock()
_COUNTERS: Counter[str] = Counter()


def incr(name: str, amount: int = 1) -> None:
    """Increment a named counter (process-local; not exported to Prometheus)."""

    with _LOCK:
        _COUNTERS[name] += amount


def snapshot() -> dict[str, int]:
    """Return a copy of current counter values."""

    with _LOCK:
        return dict(_COUNTERS)


def reset_metrics() -> None:
    """Clear all counters (tests)."""

    with _LOCK:
        _COUNTERS.clear()


def as_mapping() -> Mapping[str, int]:
    """Read-only view helper for ops payloads."""

    return snapshot()
