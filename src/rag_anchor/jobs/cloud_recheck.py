"""Schedule and execute bounded access rechecks for imported cloud documents."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from rag_anchor.config import Settings
from rag_anchor.db.models import (
    CloudDocumentSource,
    Document,
    Job,
    KnowledgeBase,
    WorkerHeartbeat,
)
from rag_anchor.db.repositories import lock_knowledge_base
from rag_anchor.jobs.models import EVALUATION_JOB_KINDS, KIND_RECHECK_CLOUD_DOCS
from rag_anchor.jobs.service import JobService
from rag_anchor.sources.cloud_access import (
    RECHECK_INTERVAL,
    RETRY_INTERVAL,
    ApprovedBinding,
    approved_binding,
    current_source,
    retire_source,
)
from rag_anchor.sources.cloud_docs import CloudSourceError

if TYPE_CHECKING:
    from rag_anchor.jobs.lease import ExecutionContext

logger = logging.getLogger(__name__)
_BATCH_LIMIT = 5
_KNOWLEDGE_BASE_LIMIT = 10
CLOUD_DOCS_WORKER_PROTOCOL = 2


def cloud_workers_ready(
    session: Session,
    settings: Settings,
    now: datetime | None = None,
) -> bool:
    """Require a matching configuration on every known online consumer."""
    config = settings.cloud_docs
    if config is None:
        return False
    now = now or datetime.now(UTC)
    running = select(Job.worker_id).where(
        Job.kind.not_in(EVALUATION_JOB_KINDS),
        Job.status == "running",
        Job.lease_expires_at > now,
    )
    consumers = session.scalars(
        select(WorkerHeartbeat.meta_json).where(
            WorkerHeartbeat.meta_json["role"].astext.is_distinct_from("evaluation"),
            or_(
                WorkerHeartbeat.updated_at
                > now - timedelta(seconds=settings.worker_heartbeat_stale_seconds),
                WorkerHeartbeat.worker_id.in_(running),
            ),
        )
    ).all()
    key = config.worker_key()
    return bool(consumers) and all(
        meta is not None
        and meta.get("cloud_docs_protocol") == CLOUD_DOCS_WORKER_PROTOCOL
        and meta.get("cloud_docs_config") == key
        for meta in consumers
    )


def cloud_recheck_keys(settings: Settings) -> tuple[str, ...]:
    config = settings.cloud_docs
    if config is None:
        return ()
    return tuple(config.scope_key(approval) for approval in config.approvals)


def enqueue_due_cloud_rechecks(
    session: Session, settings: Settings, now: datetime
) -> int:
    keys = cloud_recheck_keys(settings)
    if not keys:
        return 0
    due = (
        select(
            Document.knowledge_base_id.label("kb_id"),
            CloudDocumentSource.approval_key,
            func.min(CloudDocumentSource.next_check_at).label("oldest"),
        )
        .join(CloudDocumentSource, CloudDocumentSource.document_id == Document.id)
        .where(
            CloudDocumentSource.allowed,
            CloudDocumentSource.approval_key.in_(keys),
            CloudDocumentSource.next_check_at <= now,
        )
        .group_by(Document.knowledge_base_id, CloudDocumentSource.approval_key)
        .subquery()
    )
    job_key = Job.payload_json["approval_key"].astext
    pending = select(Job.id).where(
        Job.kind == KIND_RECHECK_CLOUD_DOCS,
        Job.status.in_(("pending", "running")),
    )
    targets = session.execute(
        select(KnowledgeBase.id, due.c.approval_key)
        .join(due, due.c.kb_id == KnowledgeBase.id)
        .where(
            ~pending.where(
                Job.knowledge_base_id == KnowledgeBase.id, job_key == due.c.approval_key
            ).exists()
        )
        .order_by(due.c.oldest, KnowledgeBase.id)
        .limit(_KNOWLEDGE_BASE_LIMIT)
        .with_for_update(of=KnowledgeBase, skip_locked=True)
    ).all()
    jobs = JobService(session, max_attempts=settings.job_max_attempts)
    queued = 0
    for kb_id, key in targets:
        scope = approved_binding(session, settings, kb_id)
        if scope is None or scope.key != key:
            continue
        # Recheck after taking the KB lock with a fresh statement snapshot.
        if session.scalar(
            select(
                pending.where(Job.knowledge_base_id == kb_id, job_key == key).exists()
            )
        ):
            continue
        jobs.enqueue_cloud_recheck(kb_id, approval_key=key)
        queued += 1
    return queued


def run_cloud_recheck(
    session: Session, job: Job, settings: Settings, execution: ExecutionContext | None
) -> None:
    from rag_anchor.jobs.retry import PermanentJobError

    if execution is None:
        raise PermanentJobError("cloud access rechecks require an independent worker")
    counts = {"success_count": 0, "skip_count": 0, "fail_count": 0}
    scope = approved_binding(session, settings, job.knowledge_base_id)
    if scope is not None and (job.payload_json or {}).get("approval_key") == scope.key:
        ids = session.scalars(
            select(CloudDocumentSource.document_id)
            .where(
                CloudDocumentSource.binding_id == scope.id,
                CloudDocumentSource.approval_key == scope.key,
                CloudDocumentSource.allowed,
                CloudDocumentSource.next_check_at <= datetime.now(UTC),
            )
            .order_by(
                CloudDocumentSource.next_check_at, CloudDocumentSource.document_id
            )
            .limit(_BATCH_LIMIT)
        ).all()
        session.rollback()
        for document_id in ids:
            count_key = _recheck_one(session, settings, execution, scope, document_id)
            counts[count_key] += 1
    claimed = execution.lock_claim(session)
    claimed.result_json = counts
    session.flush()


def _recheck_one(
    session: Session,
    settings: Settings,
    execution: ExecutionContext,
    scope: ApprovedBinding,
    document_id: str,
) -> str:
    execution.checkpoint()
    kb_id = scope.approval.knowledge_base_id
    source = current_source(session, document_id)
    now = datetime.now(UTC)
    if (
        source is None
        or not source.allowed
        or source.next_check_at > now
        or not scope.matches(source)
        or approved_binding(session, settings, kb_id) != scope
    ):
        session.rollback()
        return "skip_count"
    generation = source.generation
    target = scope.target(source)
    session.rollback()

    with settings.cloud_docs_factory(
        scope.config,
        scope.approval,
        checkpoint=execution.checkpoint,
        total_seconds=12,
    ) as client:
        try:
            client.inspect(target)
        except CloudSourceError as exc:
            outcome = (
                "revoked" if exc.reason == "source_access_revoked" else "unavailable"
            )
        else:
            outcome = "allowed"

    now = datetime.now(UTC)
    with session.begin():
        lock_knowledge_base(session, kb_id)
        claimed = execution.lock_claim(session)
        source = current_source(session, document_id)
        if (
            source is None
            or not source.allowed
            or source.generation != generation
            or source.next_check_at > now
            or approved_binding(session, settings, kb_id) != scope
        ):
            return "skip_count"
        source.check_job_id = claimed.id
        if outcome == "revoked":
            retire_source(session, source, now)
        elif outcome == "unavailable":
            source.generation += 1
            source.check_outcome = outcome
            source.next_check_at = now + RETRY_INTERVAL
            if now - source.last_checked_at >= timedelta(minutes=30):
                logger.warning(
                    "cloud_source_access_check_overdue",
                    extra={
                        "document_id": document_id,
                        "job_id": claimed.id,
                        "last_checked_at": source.last_checked_at.isoformat(),
                    },
                )
            return "fail_count"
        else:
            source.check_outcome = outcome
            source.last_checked_at = now
            source.next_check_at = now + RECHECK_INTERVAL
    return "success_count"
