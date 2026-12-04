"""Enqueue and read control-plane jobs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from rag_anchor.api.exceptions import ConflictError, ResourceNotFoundError
from rag_anchor.db.models import Document, Job, KnowledgeBase
from rag_anchor.jobs.models import (
    JOB_KINDS,
    JOB_STATUSES,
    KIND_REINDEX_DOCUMENT,
    KIND_REINDEX_KB,
    KIND_SYNC_KB,
    JobKind,
)

_TERMINAL = frozenset({"succeeded", "failed", "cancelled"})


@dataclass(frozen=True, slots=True)
class JobRecord:
    id: str
    kind: str
    status: str
    knowledge_base_id: str
    document_id: str | None
    error_message: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    attempt: int = 0
    max_attempts: int = 3
    cancel_requested_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class JobListPage:
    total: int
    offset: int
    limit: int
    items: tuple[JobRecord, ...]


class JobService:
    """Persist job rows; execution is delegated to an executor."""

    def __init__(self, session: Session, *, max_attempts: int = 3) -> None:
        self._session = session
        self._max_attempts = max_attempts

    def enqueue_reindex_knowledge_base(
        self, knowledge_base_id: str, *, trace_id: str | None = None
    ) -> JobRecord:
        kb = self._session.get(KnowledgeBase, knowledge_base_id)
        if kb is None:
            raise ResourceNotFoundError(
                f"knowledge base not found: {knowledge_base_id}"
            )
        return self._enqueue(
            kind=KIND_REINDEX_KB,
            knowledge_base_id=knowledge_base_id,
            document_id=None,
            trace_id=trace_id,
        )

    def enqueue_reindex_document(
        self, document_id: str, *, trace_id: str | None = None
    ) -> JobRecord:
        document = self._session.get(Document, document_id)
        if document is None:
            raise ResourceNotFoundError(f"document not found: {document_id}")
        return self._enqueue(
            kind=KIND_REINDEX_DOCUMENT,
            knowledge_base_id=document.knowledge_base_id,
            document_id=document_id,
            trace_id=trace_id,
        )

    def enqueue_sync_knowledge_base(
        self, knowledge_base_id: str, *, trace_id: str | None = None
    ) -> JobRecord:
        kb = self._session.get(KnowledgeBase, knowledge_base_id)
        if kb is None:
            raise ResourceNotFoundError(
                f"knowledge base not found: {knowledge_base_id}"
            )
        return self._enqueue(
            kind=KIND_SYNC_KB,
            knowledge_base_id=knowledge_base_id,
            document_id=None,
            trace_id=trace_id,
        )

    def get(self, job_id: str) -> JobRecord:
        job = self._session.get(Job, job_id)
        if job is None:
            raise ResourceNotFoundError(f"job not found: {job_id}")
        return self._to_record(job)

    def list(
        self,
        *,
        knowledge_base_id: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> JobListPage:
        if offset < 0:
            raise ValueError("offset must be >= 0")
        if limit < 1 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        if kind is not None and kind not in JOB_KINDS:
            raise ValueError(f"invalid job kind: {kind}")
        if status is not None and status not in JOB_STATUSES:
            raise ValueError(f"invalid job status: {status}")

        filters: list[ColumnElement[bool]] = []
        if knowledge_base_id is not None:
            filters.append(Job.knowledge_base_id == knowledge_base_id)
        if kind is not None:
            filters.append(Job.kind == kind)
        if status is not None:
            filters.append(Job.status == status)

        count_stmt = select(func.count()).select_from(Job)
        list_stmt = select(Job).order_by(Job.created_at.desc(), Job.id.desc())
        if filters:
            count_stmt = count_stmt.where(*filters)
            list_stmt = list_stmt.where(*filters)

        total = int(self._session.scalar(count_stmt) or 0)
        rows = self._session.scalars(list_stmt.offset(offset).limit(limit)).all()
        return JobListPage(
            total=total,
            offset=offset,
            limit=limit,
            items=tuple(self._to_record(row) for row in rows),
        )

    def cancel(self, job_id: str) -> JobRecord:
        """Cancel a pending job or request cancel for a running job.

        Uses ``SELECT ... FOR UPDATE`` so pending→cancelled cannot race with
        ``claim_next_job``'s pending→running. Only a still-``pending`` row may
        become ``cancelled`` and clear ``worker_id``/lease; a claimed running
        job keeps ownership and only gets ``cancel_requested_at``.
        """

        job = self._session.get(Job, job_id, with_for_update=True)
        if job is None:
            raise ResourceNotFoundError(f"job not found: {job_id}")
        if job.status in _TERMINAL:
            raise ConflictError(f"job already terminal: {job.status}")
        now = datetime.now(UTC)
        if job.status == "pending":
            job.status = "cancelled"
            job.finished_at = now
            job.lease_expires_at = None
            job.worker_id = None
        elif job.status == "running":
            if job.cancel_requested_at is None:
                job.cancel_requested_at = now
        else:
            raise ConflictError(f"job cannot be cancelled in status: {job.status}")
        self._session.flush()
        return self._to_record(job)

    def _enqueue(
        self,
        *,
        kind: JobKind,
        knowledge_base_id: str,
        document_id: str | None,
        trace_id: str | None = None,
    ) -> JobRecord:
        payload: dict[str, object] | None = None
        if trace_id and trace_id.strip():
            payload = {"trace_id": trace_id.strip()}
        job = Job(
            id=str(uuid4()),
            kind=kind,
            status="pending",
            knowledge_base_id=knowledge_base_id,
            document_id=document_id,
            attempt=0,
            max_attempts=self._max_attempts,
            payload_json=payload,
        )
        self._session.add(job)
        self._session.flush()
        return self._to_record(job)

    @staticmethod
    def _to_record(job: Job) -> JobRecord:
        return JobRecord(
            id=job.id,
            kind=job.kind,
            status=job.status,
            knowledge_base_id=job.knowledge_base_id,
            document_id=job.document_id,
            error_message=job.error_message,
            created_at=job.created_at,
            started_at=job.started_at,
            finished_at=job.finished_at,
            attempt=int(job.attempt),
            max_attempts=int(job.max_attempts),
            cancel_requested_at=job.cancel_requested_at,
        )
