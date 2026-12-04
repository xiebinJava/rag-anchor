"""Job submit helpers: enqueue-only by default; sync mode claims+runs in-process."""

from __future__ import annotations

import logging
from collections.abc import Callable
from threading import Lock

from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.config import Settings
from rag_anchor.db.models import Job
from rag_anchor.jobs.lease import ExecutionContext, owns_running_job
from rag_anchor.jobs.queue import (
    claim_job_by_id,
    queue_claim_session,
    reclaim_expired_leases,
)
from rag_anchor.jobs.runner import (
    execute_job,
    finalize_job_failure,
    finalize_job_success,
)
from rag_anchor.jobs.worker import default_worker_id
from rag_anchor.observability.trace import log_extra, trace_scope

logger = logging.getLogger("rag_anchor.jobs")


class PgQueueJobExecutor:
    """Default API-side submitter: jobs stay pending for an external worker.

    When ``sync=True`` (tests), the submit path claims and executes immediately
    in the API process so integration tests need no long-lived worker.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        *,
        sync: bool = False,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._sync = sync
        self._sync_submit_lock = Lock()
        self._worker_id = f"api-sync-{default_worker_id()}"

    def submit(self, job_id: str) -> None:
        if not self._sync:
            logger.debug("job_enqueued_for_worker", extra=log_extra(job_id=job_id))
            return
        # Synchronous execution has no worker polling behind it. Let an
        # in-process submission finish before attempting the next claim.
        with self._sync_submit_lock:
            self.run(job_id)

    def run(self, job_id: str) -> None:
        """Claim the specific pending job if still available, then execute."""

        with queue_claim_session(self._session_factory) as session:
            reclaim_expired_leases(session)
            claimed = claim_job_by_id(
                session,
                job_id,
                worker_id=self._worker_id,
                lease_seconds=self._settings.job_lease_seconds,
            )
            if claimed is None:
                existing = session.get(Job, job_id)
                if existing is None:
                    logger.warning("job_missing", extra=log_extra(job_id=job_id))
                session.commit()
                return
            session.commit()
            claimed_attempt = claimed.attempt
            raw_payload = claimed.payload_json
            payload = raw_payload if isinstance(raw_payload, dict) else {}
            trace_id = None
            raw = payload.get("trace_id")
            if isinstance(raw, str) and raw.strip():
                trace_id = raw.strip()

        execution = ExecutionContext(
            session_factory=self._session_factory,
            job_id=job_id,
            worker_id=self._worker_id,
            lease_seconds=self._settings.job_lease_seconds,
            trace_id=trace_id,
            expected_attempt=claimed_attempt,
        )
        execution.start()
        try:
            with trace_scope(trace_id or job_id):
                with self._session_factory() as session:
                    claimed = session.get(Job, job_id)
                    if claimed is None or not owns_running_job(
                        claimed, self._worker_id, expected_attempt=claimed_attempt
                    ):
                        return
                    try:
                        execute_job(
                            session, claimed, self._settings, execution=execution
                        )
                        session.refresh(claimed)
                        wrote = finalize_job_success(
                            session,
                            claimed,
                            worker_id=self._worker_id,
                            expected_attempt=claimed_attempt,
                            execution=execution,
                        )
                        if wrote:
                            session.commit()
                        else:
                            session.rollback()
                    except Exception as exc:  # noqa: BLE001
                        session.rollback()
                        with self._session_factory() as fail_session:
                            row = fail_session.get(Job, job_id)
                            if row is not None and row.status == "running":
                                wrote = finalize_job_failure(
                                    fail_session,
                                    row,
                                    exc,
                                    worker_id=self._worker_id,
                                    expected_attempt=claimed_attempt,
                                )
                                if wrote:
                                    fail_session.commit()
                                else:
                                    fail_session.rollback()
        finally:
            execution.stop()


# Backward-compatible alias used by older imports/tests.
InProcessJobExecutor = PgQueueJobExecutor


def build_job_submitter(
    executor: PgQueueJobExecutor,
) -> Callable[[str], None]:
    return executor.submit
