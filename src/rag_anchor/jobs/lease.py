"""Lease heartbeat and cooperative cancel checks during job execution."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy.orm import Session, SessionTransaction, sessionmaker

from rag_anchor.db.models import Job
from rag_anchor.jobs.queue import heartbeat_job
from rag_anchor.observability.trace import log_extra

logger = logging.getLogger("rag_anchor.jobs")


class JobLeaseLost(Exception):
    """Raised when this worker no longer owns the running job lease."""


@dataclass(slots=True)
class ExecutionContext:
    """Periodic lease renewal + cancel/ownership checks for one running job.

    Heartbeats commit on a dedicated short-lived session so a long execute
    transaction cannot hide lease extensions from reclaimers. Design interval
    is approximately ``lease_ttl / 3``.
    """

    session_factory: sessionmaker[Session]
    job_id: str
    worker_id: str
    lease_seconds: int
    trace_id: str | None = None
    expected_attempt: int | None = None
    maintenance: Callable[[], None] | None = None
    _interval: float = field(init=False, repr=False)
    _last_heartbeat_mono: float = field(init=False, repr=False)
    _stop: threading.Event = field(init=False, repr=False)
    _thread: threading.Thread | None = field(init=False, default=None, repr=False)
    _lost: bool = field(init=False, default=False, repr=False)
    _cancel_requested: bool = field(init=False, default=False, repr=False)
    _lock: threading.Lock = field(init=False, repr=False)
    _publication_tx: SessionTransaction | None = field(
        init=False, default=None, repr=False
    )

    def __post_init__(self) -> None:
        self._interval = max(1.0, float(self.lease_seconds) / 3.0)
        self._last_heartbeat_mono = time.monotonic()
        self._stop = threading.Event()
        self._lock = threading.Lock()

    def start(self) -> None:
        """Start the background lease heartbeat loop."""

        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._heartbeat_loop,
            name=f"job-lease-{self.job_id[:8]}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop the background heartbeat loop."""

        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(2.0, self._interval + 1.0))
        self._thread = None

    def _heartbeat_loop(self) -> None:
        # Initial wait so claim's lease covers the first interval.
        while not self._stop.wait(self._interval):
            try:
                self._renew_lease(force=True)
                if self.maintenance is not None:
                    self.maintenance()
            except Exception:  # noqa: BLE001 - never kill the worker from the helper
                logger.exception(
                    "job_lease_heartbeat_failed",
                    extra=log_extra(job_id=self.job_id, worker_id=self.worker_id),
                )

    def _renew_lease(self, *, force: bool = False) -> bool:
        """Extend the lease when due. Returns False if ownership was lost."""

        now_mono = time.monotonic()
        with self._lock:
            if self._publication_tx is not None:
                return True
            if self._lost or self._cancel_requested:
                return False
            if not force and (now_mono - self._last_heartbeat_mono) < self._interval:
                return True
        with self.session_factory() as session:
            ok = heartbeat_job(
                session,
                job_id=self.job_id,
                worker_id=self.worker_id,
                lease_seconds=self.lease_seconds,
                expected_attempt=self.expected_attempt,
            )
            if ok:
                job = session.get(Job, self.job_id)
                if job is not None and job.cancel_requested_at is not None:
                    with self._lock:
                        self._cancel_requested = True
                session.commit()
                with self._lock:
                    self._last_heartbeat_mono = time.monotonic()
                return True
            session.rollback()
        with self._lock:
            # An in-flight heartbeat can resume after publication committed.
            if self._publication_tx is not None:
                return True
            self._lost = True
        logger.warning(
            "job_lease_lost",
            extra=log_extra(job_id=self.job_id, worker_id=self.worker_id),
        )
        return False

    def still_owns(self) -> bool:
        """Return whether this worker still appears to own the lease."""

        with self._lock:
            return not self._lost

    def cancel_requested(self) -> bool:
        with self._lock:
            return self._cancel_requested

    def checkpoint(self, work_session: Session | None = None) -> None:
        """Boundary hook: renew lease if due and surface cancel/lost ownership.

        Prefer calling at sync page / reindex batch boundaries. Raises
        ``JobCancelled`` (imported lazily via runner) or ``JobLeaseLost``.
        """

        from rag_anchor.jobs.runner import JobCancelled

        if not self._renew_lease(force=False):
            if self.cancel_requested():
                raise JobCancelled()
            raise JobLeaseLost(
                f"job {self.job_id} lease no longer owned by {self.worker_id}"
            )
        if work_session is not None:
            job = work_session.get(Job, self.job_id, populate_existing=True)
            self._check_claim(job)
        else:
            with self.session_factory() as session:
                self._check_claim(session.get(Job, self.job_id))

    def lock_claim(self, session: Session, *, allow_cancelled: bool = False) -> Job:
        """Fence a write on this worker's current lease inside the transaction."""
        job = session.get(
            Job, self.job_id, with_for_update=True, populate_existing=True
        )
        self._check_claim(job, allow_cancelled=allow_cancelled)
        assert job is not None
        return job

    def lock_publication(self, session: Session) -> None:
        """Validate the live claim, then protect publication through commit."""
        self.lock_claim(session)
        transaction = session.get_nested_transaction() or session.get_transaction()
        assert transaction is not None
        with self._lock:
            self._publication_tx = transaction

    def holds_publication_lock(self, session: Session, job: Job) -> bool:
        transaction = session.get_nested_transaction() or session.get_transaction()
        return (
            transaction is not None
            and transaction is self._publication_tx
            and transaction.is_active
            and job.id == self.job_id
            and job.status == "running"
            and job.worker_id == self.worker_id
            and job.attempt == self.expected_attempt
        )

    def _check_claim(self, job: Job | None, *, allow_cancelled: bool = False) -> None:
        from rag_anchor.jobs.runner import JobCancelled

        if job is None or not owns_running_job(
            job, self.worker_id, expected_attempt=self.expected_attempt
        ):
            with self._lock:
                self._lost = True
            raise JobLeaseLost(f"job {self.job_id} lease is no longer active")
        if job.cancel_requested_at is not None and not allow_cancelled:
            with self._lock:
                self._cancel_requested = True
            raise JobCancelled()


def owns_running_job(
    job: Job,
    worker_id: str,
    *,
    expected_attempt: int | None = None,
    now: datetime | None = None,
) -> bool:
    """Check the worker and, when supplied, the current attempt and expiry."""
    if job.status != "running" or job.worker_id != worker_id:
        return False
    return expected_attempt is None or (
        job.attempt == expected_attempt
        and job.lease_expires_at is not None
        and job.lease_expires_at > (now or datetime.now(UTC))
    )


def verify_ownership_or_skip(
    session: Session,
    job: Job,
    worker_id: str | None,
    *,
    action: str,
    expected_attempt: int | None = None,
    now: datetime | None = None,
) -> bool:
    """Refresh and verify ownership before a terminal write.

    Returns False when ``worker_id`` is provided but the row is no longer owned
    by that worker (e.g. lease reclaimed). Callers must not stamp terminal
    status in that case.
    """

    if worker_id is None:
        return True
    if expected_attempt is None:
        session.refresh(job)
    else:
        session.refresh(job, with_for_update=True)
    if owns_running_job(job, worker_id, expected_attempt=expected_attempt, now=now):
        return True
    logger.warning(
        "job_finalize_skipped_lost_ownership",
        extra=log_extra(
            job_id=job.id,
            worker_id=worker_id,
            status=job.status,
            current_worker_id=job.worker_id,
            action=action,
        ),
    )
    return False


# Typing alias for optional step hooks passed into sync/index paths.
StepHook = Callable[[], None]
