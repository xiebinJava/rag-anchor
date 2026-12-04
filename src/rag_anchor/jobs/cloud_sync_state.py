"""Keep the cloud synchronization ledger in step with terminal jobs."""

from sqlalchemy import update
from sqlalchemy.orm import Session

from rag_anchor.db.models import Job, SyncRun
from rag_anchor.jobs.models import KIND_SYNC_CLOUD_DOCS


def set_cloud_sync_terminal(session: Session, job: Job) -> None:
    if job.kind != KIND_SYNC_CLOUD_DOCS or job.status not in {"failed", "cancelled"}:
        return
    session.execute(
        update(SyncRun)
        .where(SyncRun.job_id == job.id)
        .values(
            status="failed",
            finished_at=job.finished_at,
            error_message="cancelled"
            if job.status == "cancelled"
            else job.error_message,
        )
    )
