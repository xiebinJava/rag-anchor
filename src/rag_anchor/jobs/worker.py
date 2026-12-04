"""Independent Postgres job worker process."""

from __future__ import annotations

import argparse
import logging
import os
import socket
import time
import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.config import Settings, get_settings
from rag_anchor.db.models import Job
from rag_anchor.db.session import create_engine, create_session_factory
from rag_anchor.jobs.lease import ExecutionContext
from rag_anchor.jobs.queue import (
    claim_next_job,
    reclaim_expired_leases,
    touch_worker_heartbeat,
)
from rag_anchor.jobs.runner import (
    execute_job,
    finalize_job_failure,
    finalize_job_success,
)
from rag_anchor.observability.logging import install_redaction_filter
from rag_anchor.observability.trace import log_extra, trace_scope

logger = logging.getLogger("rag_anchor.jobs.worker")


def wait_for_schema(
    session_factory: sessionmaker[Session],
    *,
    timeout_seconds: float = 60.0,
    poll_seconds: float = 1.0,
) -> None:
    """Block until required job tables exist (migrations finished)."""

    deadline = time.time() + timeout_seconds
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            with session_factory() as session:
                session.execute(text("SELECT 1 FROM jobs LIMIT 1"))
                session.execute(text("SELECT 1 FROM worker_heartbeats LIMIT 1"))
            return
        except Exception as exc:  # noqa: BLE001 - retry until schema ready
            last_error = exc
            time.sleep(poll_seconds)
    raise RuntimeError(f"job schema not ready before worker start: {last_error}")


def default_worker_id() -> str:
    configured = os.environ.get("RAG_ANCHOR_WORKER_ID", "").strip()
    if configured:
        return configured
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


@dataclass(slots=True)
class JobWorker:
    """Poll, claim, and execute jobs until stopped."""

    session_factory: sessionmaker[Session]
    settings: Settings
    worker_id: str
    lease_seconds: int = 60
    poll_interval_seconds: float = 1.0

    def run_once(self) -> bool:
        """Claim and run at most one job. Returns True if a job ran."""

        with self.session_factory() as session:
            reclaim_expired_leases(session)
            touch_worker_heartbeat(
                session,
                worker_id=self.worker_id,
                meta={"lease_seconds": self.lease_seconds},
            )
            job = claim_next_job(
                session,
                worker_id=self.worker_id,
                lease_seconds=self.lease_seconds,
            )
            session.commit()
            if job is None:
                return False
            job_id = job.id
            payload = job.payload_json if isinstance(job.payload_json, dict) else {}
            trace_id = None
            raw = payload.get("trace_id")
            if isinstance(raw, str) and raw.strip():
                trace_id = raw.strip()

        execution = ExecutionContext(
            session_factory=self.session_factory,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=self.lease_seconds,
            trace_id=trace_id,
        )
        execution.start()
        try:
            # Keep trace_id bound through finalize_* terminal status logs.
            with trace_scope(trace_id or job_id):
                with self.session_factory() as session:
                    claimed = session.get(Job, job_id)
                    if claimed is None or claimed.status != "running":
                        return False
                    if claimed.worker_id != self.worker_id:
                        return False
                    try:
                        execute_job(
                            session, claimed, self.settings, execution=execution
                        )
                        session.refresh(claimed)
                        wrote = finalize_job_success(
                            session, claimed, worker_id=self.worker_id
                        )
                        if wrote:
                            session.commit()
                        else:
                            session.rollback()
                    except Exception as exc:  # noqa: BLE001
                        session.rollback()
                        with self.session_factory() as fail_session:
                            row = fail_session.get(Job, job_id)
                            if row is not None and row.status == "running":
                                wrote = finalize_job_failure(
                                    fail_session,
                                    row,
                                    exc,
                                    worker_id=self.worker_id,
                                )
                                if wrote:
                                    fail_session.commit()
                                else:
                                    fail_session.rollback()
                    return True
        finally:
            execution.stop()

    def run_forever(self, *, max_iterations: int | None = None) -> None:
        iterations = 0
        logger.info(
            "worker_started",
            extra=log_extra(
                worker_id=self.worker_id,
                lease_seconds=self.lease_seconds,
            ),
        )
        while max_iterations is None or iterations < max_iterations:
            ran = self.run_once()
            iterations += 1
            if not ran:
                time.sleep(self.poll_interval_seconds)


def build_worker(settings: Settings | None = None) -> JobWorker:
    resolved = settings or get_settings()
    engine = create_engine(resolved)
    factory = create_session_factory(engine=engine, settings=resolved)
    wait_for_schema(factory)
    return JobWorker(
        session_factory=factory,
        settings=resolved,
        worker_id=default_worker_id(),
        lease_seconds=resolved.job_lease_seconds,
        poll_interval_seconds=resolved.job_poll_interval_ms / 1000.0,
    )


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s %(name)s %(message)s",
    )
    install_redaction_filter()
    parser = argparse.ArgumentParser(prog="rag-anchor-worker")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process at most one job then exit",
    )
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=None,
        help="Stop after N poll loops (including empty polls)",
    )
    args = parser.parse_args(argv)
    worker = build_worker()
    if args.once:
        worker.run_once()
        return 0
    worker.run_forever(max_iterations=args.max_iterations)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
