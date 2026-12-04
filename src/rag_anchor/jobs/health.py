"""Operational summaries for the ordinary and evaluation queues."""

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Literal, cast

from pydantic import BaseModel
from sqlalchemy import case, false, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from rag_anchor.config import Settings
from rag_anchor.db.models import Job, WorkerHeartbeat
from rag_anchor.jobs.cloud_recheck import CLOUD_DOCS_WORKER_PROTOCOL, cloud_recheck_keys
from rag_anchor.jobs.cloud_sync_schedule import PROTOCOL as CLOUD_SYNC_PROTOCOL
from rag_anchor.jobs.evaluation import (
    EVALUATION_PROTOCOL,
    SCORING_CONFIG_FIELD,
    evaluation_config_key,
)
from rag_anchor.jobs.models import EVALUATION_JOB_KINDS
from rag_anchor.jobs.queue import job_claim_filter, job_without_publication_conflict

WorkerRole = Literal["ordinary", "evaluation"]
ROLES: tuple[WorkerRole, ...] = ("ordinary", "evaluation")
QUEUE_WAIT_ALERT_SECONDS = 60


class WorkerActivity(BaseModel):
    worker_id: str
    updated_at: datetime
    stale: bool
    role: WorkerRole
    busy: bool
    meta: dict[str, object] | None = None


class WorkerRoleHealth(BaseModel):
    total_workers: int = 0
    available_workers: int = 0


class WorkerQueueHealth(WorkerRoleHealth):
    enabled: bool
    queued: int = 0
    scheduled: int = 0
    blocked: int = 0
    oldest_wait_seconds: int | None = None
    oldest_claimable_wait_seconds: int | None = None
    succeeded_last_24h: int = 0
    failed_last_24h: int = 0
    alerts: list[Literal["worker_unavailable", "queue_wait"]]


def active_workers(
    session: Session,
    *,
    now: datetime,
    stale_seconds: int,
) -> list[WorkerActivity]:
    workers = session.scalars(select(WorkerHeartbeat)).all()
    busy = set(
        session.scalars(
            select(Job.worker_id).where(
                Job.status == "running", Job.lease_expires_at > now
            )
        )
    )
    cutoff = now - timedelta(seconds=stale_seconds)
    return [
        WorkerActivity(
            worker_id=row.worker_id,
            updated_at=row.updated_at,
            stale=row.updated_at < cutoff and row.worker_id not in busy,
            role="evaluation"
            if (row.meta_json or {}).get("role") == "evaluation"
            else "ordinary",
            busy=row.worker_id in busy,
            meta=row.meta_json,
        )
        for row in workers
    ]


def role_health(
    workers: Sequence[WorkerActivity],
) -> dict[WorkerRole, WorkerRoleHealth]:
    return {
        role: WorkerRoleHealth(
            total_workers=sum(worker.role == role for worker in workers),
            available_workers=sum(
                worker.role == role and not worker.stale for worker in workers
            ),
        )
        for role in ROLES
    }


def worker_claim_filter(
    worker: WorkerActivity, settings: Settings
) -> ColumnElement[bool] | None:
    if worker.stale:
        return None
    meta = worker.meta or {}
    if worker.role == "evaluation":
        key = meta.get("evaluation_config")
        if (
            meta.get("evaluation_protocol") != EVALUATION_PROTOCOL
            or not isinstance(key, str)
            or not key
        ):
            return None
        scoring = meta.get(SCORING_CONFIG_FIELD)
        return job_claim_filter(
            evaluation_key=key,
            scoring_key=scoring if isinstance(scoring, str) else None,
        )
    # Old heartbeats did not advertise recheck scope keys. Require the same
    # configured scope before giving those workers credit for recheck jobs.
    cloud = settings.cloud_docs
    rechecks = (
        cloud_recheck_keys(settings)
        if (
            cloud is not None
            and meta.get("cloud_docs_protocol") == CLOUD_DOCS_WORKER_PROTOCOL
            and meta.get("cloud_docs_config") == cloud.worker_key()
        )
        else ()
    )
    sync_keys = meta.get("cloud_sync_keys")
    sync = (
        tuple(key for key in cast(Sequence[object], sync_keys) if isinstance(key, str))
        if meta.get("cloud_sync_protocol") == CLOUD_SYNC_PROTOCOL
        and isinstance(sync_keys, (list, tuple))
        else ()
    )
    return job_claim_filter(cloud_recheck_keys=rechecks, cloud_sync_keys=sync)


def queue_health(
    session: Session,
    workers: Sequence[WorkerActivity],
    *,
    now: datetime,
    settings: Settings,
) -> dict[WorkerRole, WorkerQueueHealth]:
    claims: dict[WorkerRole, list[ColumnElement[bool]]] = {role: [] for role in ROLES}
    for worker in workers:
        claim_filter = worker_claim_filter(worker, settings)
        if claim_filter is not None:
            claims[worker.role].append(claim_filter)
    compatible = or_(false(), *claims["ordinary"], *claims["evaluation"])
    evaluation_enabled = settings.evaluation_enabled
    evaluation = Job.kind.in_(EVALUATION_JOB_KINDS)
    pending = Job.status == "pending"
    available = pending & ((Job.run_after.is_(None)) | (Job.run_after <= now))
    scheduled = pending & (Job.run_after > now)
    claimable = available & compatible & job_without_publication_conflict()
    recent = Job.finished_at >= now - timedelta(hours=24)
    due_since = func.greatest(Job.created_at, Job.run_after)
    rows = {
        row.is_evaluation: row
        for row in session.execute(
            select(
                evaluation.label("is_evaluation"),
                func.count().filter(available).label("queued"),
                func.count().filter(scheduled).label("scheduled"),
                func.count()
                .filter(available, ~func.coalesce(compatible, False))
                .label("blocked"),
                func.min(case((available, due_since))).label("oldest"),
                func.min(case((claimable, due_since))).label("oldest_claimable"),
                func.count().filter(recent & (Job.status == "succeeded")).label("done"),
                func.count().filter(recent & (Job.status == "failed")).label("failed"),
            )
            .where(or_(pending, recent))
            .group_by(evaluation)
        )
    }
    result: dict[WorkerRole, WorkerQueueHealth] = {}
    evaluation_key = evaluation_config_key(settings)
    for role, health in role_health(workers).items():
        is_evaluation = role == "evaluation"
        row = rows.get(is_evaluation)
        queued = int(row.queued) if row else 0
        oldest = (
            max(0, int((now - row.oldest).total_seconds()))
            if row and row.oldest is not None
            else None
        )
        blocked = int(row.blocked) if row else 0
        available_workers = (
            health.available_workers
            if not is_evaluation
            else sum(
                worker.role == role
                and not worker.stale
                and (worker.meta or {}).get("evaluation_protocol")
                == EVALUATION_PROTOCOL
                and (worker.meta or {}).get("evaluation_config") == evaluation_key
                for worker in workers
            )
        )
        alerts: list[Literal["worker_unavailable", "queue_wait"]] = []
        if (
            blocked
            or available_workers == 0
            and (not is_evaluation or evaluation_enabled or queued)
        ):
            alerts.append("worker_unavailable")
        if oldest is not None and oldest >= QUEUE_WAIT_ALERT_SECONDS:
            alerts.append("queue_wait")
        result[role] = WorkerQueueHealth(
            enabled=not is_evaluation or evaluation_enabled,
            total_workers=health.total_workers,
            available_workers=available_workers,
            queued=queued,
            blocked=blocked,
            scheduled=int(row.scheduled) if row else 0,
            oldest_wait_seconds=oldest,
            oldest_claimable_wait_seconds=(
                max(0, int((now - row.oldest_claimable).total_seconds()))
                if row and row.oldest_claimable is not None
                else None
            ),
            succeeded_last_24h=int(row.done) if row else 0,
            failed_last_24h=int(row.failed) if row else 0,
            alerts=alerts,
        )
    return result
