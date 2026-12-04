"""Durable scheduling for approved Feishu Wiki bindings."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from rag_anchor.api.exceptions import DocumentImportError, ResourceNotFoundError
from rag_anchor.config import Settings
from rag_anchor.db.models import (
    Chunk,
    CloudSyncRequest,
    CloudSyncRunItem,
    CloudSyncSchedule,
    DocumentRevision,
    Job,
    KnowledgeBase,
    KnowledgeSourceBinding,
    SyncRun,
    WorkerHeartbeat,
)
from rag_anchor.db.repositories import lock_knowledge_base
from rag_anchor.fingerprints import canonical_digest
from rag_anchor.jobs.models import EVALUATION_JOB_KINDS, KIND_SYNC_CLOUD_DOCS
from rag_anchor.jobs.runner import mark_job_cancelled
from rag_anchor.jobs.service import JobService
from rag_anchor.sources.cloud_access import ApprovedBinding, approved_binding

PROTOCOL = "cloud_sync_v1"


class ScheduleUpdate(BaseModel):
    enabled: bool
    interval_minutes: int = Field(ge=15, le=1440)
    adopt_existing: bool = False
    expected_version: int = Field(ge=0)


class SyncLaunch(BaseModel):
    client_request_id: str = Field(min_length=1, max_length=128)
    retry_run_id: str | None = Field(default=None, max_length=128)


class ScheduleData(BaseModel):
    enabled: bool
    available: bool
    version: int
    interval_minutes: int
    adopt_existing: bool
    next_run_at: datetime | None
    last_success_at: datetime | None
    blocked_until: datetime | None
    paused_reason: str | None
    active_job_id: str | None


class RunReceipt(BaseModel):
    run_id: str
    job_id: str


class CloudSyncRunData(BaseModel):
    id: str
    job_id: str
    status: str
    trigger: str
    scan_complete: bool
    success_count: int
    skip_count: int
    fail_count: int
    started_at: datetime
    finished_at: datetime | None


def cloud_sync_keys(settings: Settings) -> tuple[str, ...]:
    config = settings.cloud_docs
    if config is None or not settings.cloud_sync_enabled:
        return ()
    return tuple(config.scope_key(approval) for approval in config.approvals)


def sync_workers_ready(
    session: Session, settings: Settings, key: str, now: datetime
) -> bool:
    running = select(Job.worker_id).where(
        Job.kind.not_in(EVALUATION_JOB_KINDS),
        Job.status == "running",
        Job.lease_expires_at > now,
    )
    heartbeats = session.scalars(
        select(WorkerHeartbeat.meta_json).where(
            WorkerHeartbeat.meta_json["role"].astext.is_distinct_from("evaluation"),
            or_(
                WorkerHeartbeat.updated_at
                > now - timedelta(seconds=settings.worker_heartbeat_stale_seconds),
                WorkerHeartbeat.worker_id.in_(running),
            ),
        )
    ).all()
    return bool(heartbeats) and all(
        metadata
        and metadata.get("cloud_sync_protocol") == PROTOCOL
        and key in metadata.get("cloud_sync_keys", ())
        for metadata in heartbeats
    )


def scope_for(
    session: Session, settings: Settings, kb_id: str, *, lock: bool = False
) -> ApprovedBinding:
    if lock:
        kb = lock_knowledge_base(session, kb_id)
        if kb is None:
            raise ResourceNotFoundError("knowledge base not found")
        if kb.status != "active":
            raise DocumentImportError("source_access_revoked", 403)
    scope = approved_binding(session, settings, kb_id)
    if scope is None:
        raise ResourceNotFoundError("approved synchronization scope not found")
    return scope


def _row(session: Session, scope: ApprovedBinding) -> CloudSyncSchedule:
    row = session.get(
        CloudSyncSchedule, scope.id, with_for_update=True, populate_existing=True
    )
    if row is None:
        row = CloudSyncSchedule(
            binding_id=scope.id,
            approval_key=scope.key,
            version=0,
            enabled=False,
            adopt_existing=False,
            interval_minutes=60,
        )
        session.add(row)
        session.flush()
    return row


def _release_previous_approval(
    session: Session, row: CloudSyncSchedule, key: str
) -> None:
    if row.active_job_id is None:
        return
    job = session.get(
        Job, row.active_job_id, with_for_update=True, populate_existing=True
    )
    if (
        job is not None
        and job.kind == KIND_SYNC_CLOUD_DOCS
        and job.status in {"pending", "running"}
        and (job.payload_json or {}).get("binding_id") == row.binding_id
    ):
        if (job.payload_json or {}).get("approval_key") == key:
            return
        # The library and schedule locks serialize scope rotation with publication.
        # Clearing the lease here also fences a Worker still running the old claim.
        mark_job_cancelled(session, job)
    row.active_job_id = None


def _active_run(session: Session, row: CloudSyncSchedule, key: str) -> SyncRun | None:
    if row.active_job_id is None:
        return None
    job = session.get(Job, row.active_job_id, populate_existing=True)
    if (
        job is None
        or job.status not in {"pending", "running"}
        or (job.payload_json or {}).get("approval_key") != key
    ):
        return None
    return session.scalar(select(SyncRun).where(SyncRun.job_id == job.id))


def schedule_status(
    session: Session, settings: Settings, scope: ApprovedBinding
) -> ScheduleData:
    row = session.get(CloudSyncSchedule, scope.id)
    now = datetime.now(UTC)
    available = settings.cloud_sync_enabled and sync_workers_ready(
        session, settings, scope.key, now
    )
    if row is None:
        return ScheduleData(
            enabled=False,
            available=available,
            version=0,
            interval_minutes=60,
            adopt_existing=False,
            next_run_at=None,
            last_success_at=None,
            blocked_until=None,
            paused_reason=None,
            active_job_id=None,
        )
    active = _active_run(session, row, scope.key)
    return ScheduleData(
        enabled=row.approval_key == scope.key
        and row.enabled
        and settings.cloud_sync_enabled,
        available=available,
        version=row.version,
        interval_minutes=row.interval_minutes,
        adopt_existing=row.adopt_existing,
        next_run_at=row.next_run_at,
        last_success_at=row.last_success_at,
        blocked_until=row.blocked_until,
        paused_reason=row.paused_reason,
        active_job_id=active.job_id if active else None,
    )


def update_schedule(
    session: Session, settings: Settings, scope: ApprovedBinding, body: ScheduleUpdate
) -> ScheduleData:
    row = _row(session, scope)
    if row.version != body.expected_version:
        raise DocumentImportError("cloud_sync_schedule_changed", 409)
    if body.enabled and not settings.cloud_sync_enabled:
        raise DocumentImportError("cloud_sync_disabled", 409)
    _release_previous_approval(session, row, scope.key)
    row.approval_key = scope.key
    row.version += 1
    row.enabled = body.enabled
    row.adopt_existing = body.adopt_existing
    row.interval_minutes = body.interval_minutes
    row.paused_reason = None
    row.next_run_at = (
        datetime.now(UTC) + timedelta(minutes=row.interval_minutes)
        if body.enabled
        else None
    )
    session.flush()
    return schedule_status(session, settings, scope)


def _launch(
    session: Session,
    settings: Settings,
    scope: ApprovedBinding,
    row: CloudSyncSchedule,
    *,
    now: datetime,
    admin_id: str | None = None,
    trace: str | None = None,
) -> SyncRun:
    if not settings.cloud_sync_enabled:
        raise DocumentImportError("cloud_sync_disabled", 409)
    if row.approval_key != scope.key:
        raise DocumentImportError("source_access_revoked", 403)
    if row.blocked_until is not None and row.blocked_until > now:
        raise DocumentImportError("cloud_sync_rate_limited", 503)
    if not sync_workers_ready(session, settings, scope.key, now):
        raise DocumentImportError("cloud_sync_worker_unavailable", 503)
    _release_previous_approval(session, row, scope.key)
    active = _active_run(session, row, scope.key)
    if active is not None:
        return active
    run_id = uuid4().hex
    job = JobService(
        session, max_attempts=settings.job_max_attempts
    ).enqueue_cloud_sync(
        scope.approval.knowledge_base_id,
        scope.id,
        scope.key,
        run_id,
        admin_id,
        trace,
    )
    run = SyncRun(
        id=run_id,
        knowledge_base_id=scope.approval.knowledge_base_id,
        binding_id=scope.id,
        job_id=job.id,
        status="running",
        checkpoint_json={
            "trigger": "manual" if admin_id is not None else "scheduled",
            "approval_key": scope.key,
            "adopt_existing": row.adopt_existing,
        },
    )
    session.add(run)
    row.active_job_id = job.id
    row.paused_reason = None
    session.flush()
    return run


def launch_manual(
    session: Session,
    settings: Settings,
    scope: ApprovedBinding,
    admin_id: str,
    body: SyncLaunch,
    trace: str,
) -> RunReceipt:
    row = _row(session, scope)
    key = (admin_id, scope.id, body.client_request_id)
    digest = canonical_digest(body.model_dump())
    saved = session.get(CloudSyncRequest, key)
    if saved is not None:
        if saved.digest != digest:
            raise DocumentImportError("cloud_sync_request_changed", 409)
        existing = session.scalar(select(SyncRun).where(SyncRun.job_id == saved.job_id))
        if existing is None:
            raise ResourceNotFoundError("cloud sync run not found")
        return RunReceipt(run_id=existing.id, job_id=saved.job_id)
    if body.retry_run_id is not None:
        prior = session.get(SyncRun, body.retry_run_id)
        prior_job = (
            session.get(Job, prior.job_id)
            if prior is not None and prior.job_id
            else None
        )
        if (
            prior is None
            or prior.binding_id != scope.id
            or (prior.checkpoint_json or {}).get("approval_key") != scope.key
        ):
            raise ResourceNotFoundError("cloud sync run not found")
        if prior_job is None or prior_job.status not in {"failed", "cancelled"}:
            raise DocumentImportError("cloud_sync_retry_not_available", 409)
    run = _launch(
        session,
        settings,
        scope,
        row,
        now=datetime.now(UTC),
        admin_id=admin_id,
        trace=trace,
    )
    assert run.job_id is not None
    session.add(
        CloudSyncRequest(
            admin_id=admin_id,
            binding_id=scope.id,
            client_request_id=body.client_request_id,
            digest=digest,
            job_id=run.job_id,
        )
    )
    return RunReceipt(run_id=run.id, job_id=run.job_id)


def enqueue_due_cloud_sync(session: Session, settings: Settings, now: datetime) -> None:
    keys = cloud_sync_keys(settings)
    if not keys:
        return
    due = session.execute(
        select(KnowledgeSourceBinding.knowledge_base_id, CloudSyncSchedule.binding_id)
        .join(
            CloudSyncSchedule, CloudSyncSchedule.binding_id == KnowledgeSourceBinding.id
        )
        .join(
            KnowledgeBase, KnowledgeBase.id == KnowledgeSourceBinding.knowledge_base_id
        )
        .where(
            KnowledgeBase.status == "active",
            CloudSyncSchedule.approval_key.in_(keys),
            CloudSyncSchedule.enabled,
            CloudSyncSchedule.next_run_at <= now,
        )
        .order_by(CloudSyncSchedule.next_run_at, CloudSyncSchedule.binding_id)
        .limit(10)
        .with_for_update(of=KnowledgeBase, skip_locked=True)
    ).all()
    for kb_id, binding_id in due:
        try:
            scope = scope_for(session, settings, kb_id, lock=True)
        except (ResourceNotFoundError, DocumentImportError):
            continue
        if scope.id != binding_id:
            continue
        row = _row(session, scope)
        if not row.enabled or row.next_run_at is None or row.next_run_at > now:
            continue
        try:
            _launch(session, settings, scope, row, now=now)
        except DocumentImportError as exc:
            row.paused_reason = exc.reason
        else:
            row.next_run_at = now + timedelta(minutes=row.interval_minutes)


def prune_cloud_sync(session: Session, now: datetime) -> None:
    cutoff = now - timedelta(days=90)
    requests = (
        select(CloudSyncRequest).where(CloudSyncRequest.created_at <= cutoff).limit(100)
    )
    for request in session.scalars(requests.with_for_update(skip_locked=True)):
        session.delete(request)
    runs = (
        select(SyncRun.id)
        .join(Job, Job.id == SyncRun.job_id)
        .where(
            Job.kind == KIND_SYNC_CLOUD_DOCS,
            Job.finished_at <= cutoff,
        )
        .limit(100)
    )
    expired = tuple(session.scalars(runs))
    if expired:
        candidates = select(CloudSyncRunItem.revision_id).where(
            CloudSyncRunItem.run_id.in_(expired)
        )
        staged_ids = select(DocumentRevision.id).where(
            DocumentRevision.id.in_(candidates),
            DocumentRevision.status == "cloud_sync_ready",
        )
        session.execute(delete(Chunk).where(Chunk.revision_id.in_(staged_ids)))
        session.execute(
            delete(DocumentRevision).where(
                DocumentRevision.id.in_(candidates),
                DocumentRevision.status == "cloud_sync_ready",
            )
        )
        session.execute(delete(SyncRun).where(SyncRun.id.in_(expired)))
