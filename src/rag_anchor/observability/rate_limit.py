"""Minimal fixed-window rate limiter for the public query endpoint."""

from __future__ import annotations

import time
from collections import defaultdict, deque
from threading import Lock


class FixedWindowRateLimiter:
    """Per-key fixed window limiter (requests per ``window_seconds``).

    ``limit_per_window <= 0`` disables limiting (always allow).
    """

    def __init__(self, *, limit_per_window: int, window_seconds: float = 60.0) -> None:
        self.limit_per_window = limit_per_window
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def allow(self, key: str, *, now: float | None = None) -> bool:
        """Return True when the request may proceed; False when limited."""

        if self.limit_per_window <= 0:
            return True
        current = time.monotonic() if now is None else now
        cutoff = current - self.window_seconds
        with self._lock:
            bucket = self._hits[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.limit_per_window:
                return False
            bucket.append(current)
            return True

    def reset(self) -> None:
        """Drop all tracked keys (tests)."""

        with self._lock:
            self._hits.clear()
