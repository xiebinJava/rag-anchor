"""Administrator routes for approved Feishu schedules and run history."""

from __future__ import annotations

from collections.abc import Callable, Generator
from typing import Annotated, cast

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.api.admin import ADMIN_NOT_FOUND_RESPONSE, ADMIN_UNAUTHORIZED_RESPONSE
from rag_anchor.api.response import ResponseResult, ensure_trace_id
from rag_anchor.config import Settings
from rag_anchor.db.models import Admin, CloudSyncRunItem, Job, SyncRun
from rag_anchor.jobs.cloud_sync_schedule import (
    CloudSyncRunData,
    RunReceipt,
    ScheduleData,
    ScheduleUpdate,
    SyncLaunch,
    launch_manual,
    schedule_status,
    scope_for,
    update_schedule,
)
from rag_anchor.jobs.models import KIND_SYNC_CLOUD_DOCS


class CloudSyncRunPage(BaseModel):
    items: list[CloudSyncRunData]
    has_more: bool


def _session(request: Request) -> Session:
    return cast(Session, request.state.db_session)


def _reply[T](request: Request, data: T) -> ResponseResult[T]:
    return ResponseResult(
        code=10000, msg="success", trace_id=ensure_trace_id(request), data=data
    )


def create_cloud_sync_router(
    settings: Settings,
    require_admin: Callable[..., Generator[Admin, None, None]],
) -> APIRouter:
    router = APIRouter(
        prefix="/api/v1/admin/knowledge-bases/{kb_id}", tags=["cloud-sync"]
    )
    errors = {
        **ADMIN_NOT_FOUND_RESPONSE,
        **ADMIN_UNAUTHORIZED_RESPONSE,
        409: {
            "model": ResponseResult[dict[str, str]],
            "description": "Cloud sync conflict",
        },
        503: {
            "model": ResponseResult[dict[str, str]],
            "description": "Cloud sync unavailable",
        },
    }

    @router.get(
        "/cloud-sync-schedule",
        response_model=ResponseResult[ScheduleData],
        responses=errors,
    )
    def status(
        kb_id: str,
        request: Request,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ScheduleData]:
        session = _session(request)
        return _reply(
            request,
            schedule_status(session, settings, scope_for(session, settings, kb_id)),
        )

    @router.put(
        "/cloud-sync-schedule",
        response_model=ResponseResult[ScheduleData],
        responses=errors,
    )
    def change(
        kb_id: str,
        body: ScheduleUpdate,
        request: Request,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ScheduleData]:
        session = _session(request)
        scope = scope_for(session, settings, kb_id, lock=True)
        status = update_schedule(session, settings, scope, body)
        session.commit()
        return _reply(request, status)

    @router.post(
        "/cloud-sync-runs",
        status_code=202,
        response_model=ResponseResult[RunReceipt],
        responses=errors,
    )
    def launch(
        kb_id: str,
        body: SyncLaunch,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[RunReceipt]:
        session = _session(request)
        scope = scope_for(session, settings, kb_id, lock=True)
        receipt = launch_manual(
            session, settings, scope, admin.id, body, ensure_trace_id(request)
        )
        session.commit()
        return _reply(request, receipt)

    @router.get(
        "/cloud-sync-runs",
        response_model=ResponseResult[CloudSyncRunPage],
        responses=errors,
    )
    def runs(
        kb_id: str,
        request: Request,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[CloudSyncRunPage]:
        session = _session(request)
        scope = scope_for(session, settings, kb_id)
        pairs = session.execute(
            select(SyncRun, Job)
            .join(Job, Job.id == SyncRun.job_id)
            .where(
                SyncRun.binding_id == scope.id,
                Job.kind == KIND_SYNC_CLOUD_DOCS,
                Job.payload_json["approval_key"].astext == scope.key,
            )
            .order_by(SyncRun.started_at.desc(), SyncRun.id.desc())
            .offset(offset)
            .limit(limit + 1)
        ).all()
        counts: dict[str, list[str]] = {}
        for run_id, status in session.execute(
            select(CloudSyncRunItem.run_id, CloudSyncRunItem.status).where(
                CloudSyncRunItem.run_id.in_([run.id for run, _ in pairs[:limit]])
            )
        ):
            counts.setdefault(run_id, []).append(status)
        items: list[CloudSyncRunData] = []
        for run, job in pairs[:limit]:
            checkpoint = run.checkpoint_json or {}
            statuses = counts.get(run.id, [])
            items.append(
                CloudSyncRunData(
                    id=run.id,
                    job_id=job.id,
                    status=job.status,
                    trigger=str(checkpoint.get("trigger", "manual")),
                    scan_complete=checkpoint.get("scan_complete") is True,
                    success_count=sum(
                        status in {"published", "retired"} for status in statuses
                    ),
                    skip_count=max(
                        run.skip_count,
                        sum(status in {"unchanged", "skipped"} for status in statuses),
                    ),
                    fail_count=sum(status == "failed" for status in statuses),
                    started_at=run.started_at,
                    finished_at=job.finished_at,
                )
            )
        return _reply(
            request, CloudSyncRunPage(items=items, has_more=len(pairs) > limit)
        )

    return router
