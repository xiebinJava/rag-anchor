"""Independent Postgres job worker process."""

from __future__ import annotations

import argparse
import logging
import os
import socket
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.config import Settings, get_settings
from rag_anchor.conversations import purge_expired_conversations
from rag_anchor.db.models import Job
from rag_anchor.db.session import create_engine, create_session_factory
from rag_anchor.feedback import purge_expired_feedback
from rag_anchor.jobs.cloud_recheck import (
    CLOUD_DOCS_WORKER_PROTOCOL,
    cloud_recheck_keys,
    enqueue_due_cloud_rechecks,
)
from rag_anchor.jobs.cloud_sync_schedule import (
    PROTOCOL as CLOUD_SYNC_PROTOCOL,
)
from rag_anchor.jobs.cloud_sync_schedule import (
    cloud_sync_keys,
    enqueue_due_cloud_sync,
    prune_cloud_sync,
)
from rag_anchor.jobs.evaluation import (
    EVALUATION_PROTOCOL,
    SCORING_CONFIG_FIELD,
    evaluation_config_key,
    maintain_evaluation_queue,
    scoring_worker_key,
)
from rag_anchor.jobs.lease import ExecutionContext, owns_running_job
from rag_anchor.jobs.models import KIND_EVALUATE_DATASET, KIND_SCORE_EVALUATION
from rag_anchor.jobs.queue import (
    claim_next_job,
    queue_claim_session,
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
from rag_anchor.uploads.imports import DocumentImportService

logger = logging.getLogger("rag_anchor.jobs.worker")


def wait_for_schema(
    session_factory: sessionmaker[Session],
    *,
    settings: Settings | None = None,
    timeout_seconds: float = 60.0,
    require_evaluation: bool = False,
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
                if require_evaluation:
                    session.execute(text("SELECT 1 FROM evaluation_run_cases LIMIT 0"))
                    session.execute(
                        text(
                            "SELECT missing_worker_since "
                            "FROM evaluation_scoring LIMIT 0"
                        )
                    )
                if settings is not None:
                    session.execute(
                        text(
                            "SELECT replacement_target_json "
                            "FROM document_imports LIMIT 0"
                        )
                    )
                if settings and (
                    settings.document_imports_enabled or settings.cloud_docs
                ):
                    session.execute(
                        text(
                            "SELECT discarded_at, binding_id, link_url, "
                            "cloud_snapshot_json "
                            "FROM document_imports LIMIT 0"
                        )
                    )
                    session.execute(
                        text(
                            "SELECT cloud_approval_key, cloud_source_revision "
                            "FROM document_revision_inputs LIMIT 0"
                        )
                    )
                if settings and settings.cloud_docs is not None:
                    session.execute(
                        text("SELECT generation FROM cloud_document_sources LIMIT 0")
                    )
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
    role: Literal["ordinary", "evaluation"] = "ordinary"
    _next_import_cleanup: float = field(init=False, default=0.0)
    _next_cloud_recheck: float = field(init=False, default=0.0)

    def maintain_evaluations(self) -> None:
        with self.session_factory.begin() as session:
            maintain_evaluation_queue(session, self.settings)

    def run_once(self) -> bool:
        """Claim and run at most one job. Returns True if a job ran."""

        with queue_claim_session(self.session_factory) as session:
            reclaim_expired_leases(session)
            now = time.monotonic()
            evaluation_key = (
                evaluation_config_key(self.settings)
                if self.role == "evaluation"
                else None
            )
            scoring_key = (
                scoring_worker_key(self.settings)
                if evaluation_key is not None
                else None
            )
            if self.role == "ordinary" and now >= self._next_import_cleanup:
                cleanup_time = datetime.now(UTC)
                DocumentImportService(session, self.settings).delete_expired(
                    now=cleanup_time
                )
                purge_expired_feedback(session, cleanup_time)
                purge_expired_conversations(session, cleanup_time)
                prune_cloud_sync(session, cleanup_time)
                self._next_import_cleanup = now + 60
            config = self.settings.cloud_docs
            meta: dict[str, object] = {
                "lease_seconds": self.lease_seconds,
                "role": self.role,
            }
            if evaluation_key is not None:
                meta.update(
                    evaluation_protocol=EVALUATION_PROTOCOL,
                    evaluation_config=evaluation_key,
                )
            elif config is not None:
                meta.update(
                    cloud_docs_protocol=CLOUD_DOCS_WORKER_PROTOCOL,
                    cloud_docs_config=config.worker_key(),
                    cloud_sync_protocol=CLOUD_SYNC_PROTOCOL,
                    cloud_sync_keys=cloud_sync_keys(self.settings),
                )
            if scoring_key is not None:
                meta[SCORING_CONFIG_FIELD] = scoring_key
            touch_worker_heartbeat(session, worker_id=self.worker_id, meta=meta)
            if (
                self.role == "ordinary"
                and config is not None
                and now >= self._next_cloud_recheck
            ):
                maintenance_now = datetime.now(UTC)
                enqueue_due_cloud_rechecks(session, self.settings, maintenance_now)
                enqueue_due_cloud_sync(session, self.settings, maintenance_now)
                self._next_cloud_recheck = now + 60
            maintain_evaluation_queue(session, self.settings)
            job = claim_next_job(
                session,
                worker_id=self.worker_id,
                lease_seconds=self.lease_seconds,
                cloud_recheck_keys=cloud_recheck_keys(self.settings),
                cloud_sync_keys=cloud_sync_keys(self.settings),
                evaluation_key=evaluation_key,
                scoring_key=scoring_key,
            )
            session.commit()
            if job is None:
                return False
            job_id = job.id
            claimed_attempt = job.attempt
            kind = job.kind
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
            expected_attempt=claimed_attempt,
            maintenance=self.maintain_evaluations,
        )
        execution.start()
        try:
            # Keep trace_id bound through finalize_* terminal status logs.
            with trace_scope(trace_id or job_id):
                if kind == KIND_SCORE_EVALUATION:
                    from rag_anchor.evaluation.scoring_execution import execute_scoring

                    execute_scoring(self.settings, execution)
                    return True
                if kind == KIND_EVALUATE_DATASET:
                    from rag_anchor.evaluation.execution import execute_evaluation

                    run_id = payload.get("run_id")
                    if isinstance(run_id, str):
                        execute_evaluation(self.settings, execution, run_id)
                        return True
                with self.session_factory() as session:
                    claimed = session.get(Job, job_id)
                    if claimed is None or not owns_running_job(
                        claimed, self.worker_id, expected_attempt=claimed_attempt
                    ):
                        return False
                    try:
                        execute_job(
                            session, claimed, self.settings, execution=execution
                        )
                        session.refresh(claimed)
                        wrote = finalize_job_success(
                            session,
                            claimed,
                            worker_id=self.worker_id,
                            expected_attempt=claimed_attempt,
                            execution=execution,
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
                                    expected_attempt=claimed_attempt,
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


def build_worker(
    settings: Settings | None = None,
    *,
    role: Literal["ordinary", "evaluation"] = "ordinary",
) -> JobWorker:
    resolved = settings or get_settings()
    engine = create_engine(resolved)
    factory = create_session_factory(engine=engine, settings=resolved)
    wait_for_schema(factory, settings=resolved, require_evaluation=True)
    return JobWorker(
        session_factory=factory,
        settings=resolved,
        worker_id=default_worker_id(),
        role=role,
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
    parser.add_argument(
        "--role", choices=("ordinary", "evaluation"), default="ordinary"
    )
    args = parser.parse_args(argv)
    worker = build_worker(role=args.role)
    if args.once:
        worker.run_once()
        return 0
    worker.run_forever(max_iterations=args.max_iterations)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
