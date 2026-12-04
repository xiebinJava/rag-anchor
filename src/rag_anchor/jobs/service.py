"""Enqueue and read control-plane jobs."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from rag_anchor.api.exceptions import ConflictError, ResourceNotFoundError
from rag_anchor.db.models import Document, DocumentRetirement, Job, KnowledgeBase
from rag_anchor.db.repositories import SqlAlchemyDocumentRepository, lock_knowledge_base
from rag_anchor.jobs.cloud_sync_state import set_cloud_sync_terminal
from rag_anchor.jobs.evaluation import set_evaluation_terminal_reason
from rag_anchor.jobs.models import (
    JOB_KINDS,
    JOB_STATUSES,
    KIND_PARSE_DOCUMENT_IMPORT,
    KIND_PUBLISH_DOCUMENT_INDEX,
    KIND_RECHECK_CLOUD_DOCS,
    KIND_REINDEX_DOCUMENT,
    KIND_REINDEX_KB,
    KIND_SYNC_CLOUD_DOCS,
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
    reparse_id: str | None = None
    target_revision_id: str | None = None
    document_title: str | None = None


@dataclass(frozen=True, slots=True)
class JobListPage:
    total: int
    offset: int
    limit: int
    items: tuple[JobRecord, ...]


DocumentIndexRejection = Literal[
    "document_not_found",
    "document_retired",
    "no_publishable_revision",
    "revision_changed",
]


@dataclass(frozen=True, slots=True)
class DocumentIndexSubmission:
    job_id: str | None = None
    error: DocumentIndexRejection | None = None


class _DocumentIndexConflict(ConflictError):
    def __init__(self, code: DocumentIndexRejection, message: str) -> None:
        super().__init__(message)
        self.code: DocumentIndexRejection = code


class JobService:
    """Persist job rows; execution is delegated to an executor."""

    def __init__(self, session: Session, *, max_attempts: int = 3) -> None:
        self._session = session
        self._max_attempts = max_attempts

    def enqueue_reindex_knowledge_base(
        self,
        knowledge_base_id: str,
        *,
        trace_id: str | None = None,
        created_by_admin_id: str | None = None,
        reparse_id: str | None = None,
    ) -> JobRecord:
        kb = (
            self._session.get(KnowledgeBase, knowledge_base_id)
            if reparse_id is None
            else lock_knowledge_base(self._session, knowledge_base_id)
        )
        if kb is None:
            raise ResourceNotFoundError(
                f"knowledge base not found: {knowledge_base_id}"
            )
        document_id = None
        if reparse_id is not None:
            candidate = SqlAlchemyDocumentRepository(
                self._session
            ).get_reparse_candidate(knowledge_base_id, reparse_id)
            if candidate is None:
                raise ConflictError("reparse candidate is no longer available")
            existing = self._session.scalars(
                select(Job).where(
                    Job.knowledge_base_id == knowledge_base_id,
                    Job.kind == KIND_REINDEX_KB,
                    Job.status.in_(("pending", "running")),
                    Job.payload_json["reparse_id"].as_string() == reparse_id,
                )
            ).first()
            if existing is not None:
                return self._to_record(existing)
            document_id = candidate.document_id

        return self._enqueue(
            kind=KIND_REINDEX_KB,
            knowledge_base_id=knowledge_base_id,
            document_id=document_id,
            trace_id=trace_id,
            created_by_admin_id=created_by_admin_id,
            payload={"reparse_id": reparse_id} if reparse_id is not None else None,
        )

    def enqueue_reindex_document(
        self,
        document_id: str,
        *,
        trace_id: str | None = None,
        created_by_admin_id: str | None = None,
    ) -> JobRecord:
        document = self._session.get(Document, document_id)
        if document is None:
            raise ResourceNotFoundError(f"document not found: {document_id}")
        return self._enqueue(
            kind=KIND_REINDEX_DOCUMENT,
            knowledge_base_id=document.knowledge_base_id,
            document_id=document_id,
            trace_id=trace_id,
            created_by_admin_id=created_by_admin_id,
        )

    def enqueue_publish_document_index(
        self,
        document_id: str,
        *,
        expected_revision_id: str | None = None,
        trace_id: str | None = None,
        created_by_admin_id: str | None = None,
    ) -> JobRecord:
        document = self._session.get(Document, document_id)
        if document is None:
            raise ResourceNotFoundError(f"document not found: {document_id}")
        self._lock_publishable_knowledge_base(document.knowledge_base_id)
        self._session.refresh(document)
        return self._enqueue_document_index(
            document, expected_revision_id, trace_id, created_by_admin_id
        )

    def enqueue_publish_document_indexes(
        self,
        knowledge_base_id: str,
        targets: Sequence[tuple[str, str]],
        *,
        trace_id: str,
        created_by_admin_id: str,
    ) -> list[DocumentIndexSubmission]:
        self._lock_publishable_knowledge_base(knowledge_base_id)
        results: list[DocumentIndexSubmission] = []
        for document_id, revision_id in targets:
            document = self._session.get(Document, document_id, populate_existing=True)
            if document is None or document.knowledge_base_id != knowledge_base_id:
                results.append(DocumentIndexSubmission(error="document_not_found"))
                continue
            try:
                job = self._enqueue_document_index(
                    document, revision_id, trace_id, created_by_admin_id
                )
            except _DocumentIndexConflict as exc:
                results.append(DocumentIndexSubmission(error=exc.code))
            else:
                results.append(DocumentIndexSubmission(job_id=job.id))
        return results

    def list_document_index_jobs(
        self, knowledge_base_id: str, job_ids: Sequence[str]
    ) -> list[tuple[JobRecord, str | None]]:
        if self._session.get(KnowledgeBase, knowledge_base_id) is None:
            raise ResourceNotFoundError("knowledge base not found")
        rows = self._session.execute(
            self._jobs_with_titles().where(
                Job.knowledge_base_id == knowledge_base_id,
                Job.kind == KIND_PUBLISH_DOCUMENT_INDEX,
                Job.id.in_(job_ids),
            )
        )
        return [(self._to_record(job, title), title) for job, title in rows]

    def _lock_publishable_knowledge_base(self, knowledge_base_id: str) -> None:
        kb = lock_knowledge_base(self._session, knowledge_base_id)
        if kb is None:
            raise ResourceNotFoundError("knowledge base not found")
        if kb.status != "active":
            raise ConflictError("knowledge base is not active")

    def _enqueue_document_index(
        self,
        document: Document,
        expected_revision_id: str | None,
        trace_id: str | None,
        created_by_admin_id: str | None,
    ) -> JobRecord:
        if self._session.get(DocumentRetirement, document.id) is not None:
            raise _DocumentIndexConflict("document_retired", "document is retired")
        repository = SqlAlchemyDocumentRepository(self._session)
        candidate = repository.get_publishable_document_revision(document)
        if candidate is None:
            raise _DocumentIndexConflict(
                "no_publishable_revision", "document has no publishable revision"
            )
        if expected_revision_id is not None and candidate.id != expected_revision_id:
            raise _DocumentIndexConflict(
                "revision_changed", "document revision changed"
            )

        existing = self._session.scalar(
            select(Job)
            .where(
                Job.document_id == document.id,
                Job.kind == KIND_PUBLISH_DOCUMENT_INDEX,
                Job.status.in_(("pending", "running")),
                Job.payload_json["target_revision_id"].as_string() == candidate.id,
            )
            .limit(1)
        )
        if existing is not None:
            return self._to_record(existing)
        return self._enqueue(
            kind=KIND_PUBLISH_DOCUMENT_INDEX,
            knowledge_base_id=document.knowledge_base_id,
            document_id=document.id,
            trace_id=trace_id,
            created_by_admin_id=created_by_admin_id,
            payload={"target_revision_id": candidate.id},
        )

    def enqueue_sync_knowledge_base(
        self,
        knowledge_base_id: str,
        *,
        trace_id: str | None = None,
        created_by_admin_id: str | None = None,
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
            created_by_admin_id=created_by_admin_id,
        )

    def enqueue_document_import(
        self,
        knowledge_base_id: str,
        *,
        import_id: str,
        admin_id: str,
        trace_id: str,
        pdf_ocr_policy: str | None = None,
    ) -> JobRecord:
        payload: dict[str, object] = {"import_id": import_id}
        if pdf_ocr_policy is not None:
            payload["pdf_ocr_policy"] = pdf_ocr_policy
        return self._enqueue(
            kind=KIND_PARSE_DOCUMENT_IMPORT,
            knowledge_base_id=knowledge_base_id,
            document_id=None,
            trace_id=trace_id,
            created_by_admin_id=admin_id,
            payload=payload,
        )

    def enqueue_cloud_sync(
        self,
        kb_id: str,
        binding_id: str,
        approval_key: str,
        run_id: str,
        admin_id: str | None,
        trace: str | None,
    ) -> JobRecord:
        return self._enqueue(
            kind=KIND_SYNC_CLOUD_DOCS,
            knowledge_base_id=kb_id,
            document_id=None,
            trace_id=trace,
            created_by_admin_id=admin_id,
            payload={
                "binding_id": binding_id,
                "approval_key": approval_key,
                "run_id": run_id,
            },
        )

    def enqueue_cloud_recheck(
        self, knowledge_base_id: str, *, approval_key: str
    ) -> JobRecord:
        return self._enqueue(
            kind=KIND_RECHECK_CLOUD_DOCS,
            knowledge_base_id=knowledge_base_id,
            document_id=None,
            payload={"approval_key": approval_key},
        )

    def get(self, job_id: str) -> JobRecord:
        row = self._session.execute(
            self._jobs_with_titles().where(Job.id == job_id)
        ).one_or_none()
        if row is None:
            raise ResourceNotFoundError(f"job not found: {job_id}")
        job, title = row
        return self._to_record(job, title)

    @staticmethod
    def _jobs_with_titles():
        return select(Job, Document.title).outerjoin(
            Document,
            (Document.id == Job.document_id)
            & (Document.knowledge_base_id == Job.knowledge_base_id),
        )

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
        list_stmt = self._jobs_with_titles().order_by(
            Job.created_at.desc(), Job.id.desc()
        )
        if filters:
            count_stmt = count_stmt.where(*filters)
            list_stmt = list_stmt.where(*filters)

        total = int(self._session.scalar(count_stmt) or 0)
        rows = self._session.execute(list_stmt.offset(offset).limit(limit)).all()
        return JobListPage(
            total=total,
            offset=offset,
            limit=limit,
            items=tuple(self._to_record(job, title) for job, title in rows),
        )

    def cancel(self, job_id: str, *, admin_id: str | None = None) -> JobRecord:
        """Cancel a pending job or request cancel for a running job.

        Uses ``SELECT ... FOR UPDATE`` so pending→cancelled cannot race with
        ``claim_next_job``'s pending→running. Only a still-``pending`` row may
        become ``cancelled`` and clear ``worker_id``/lease; a claimed running
        job keeps ownership and only gets ``cancel_requested_at``.
        """

        job = self._session.get(Job, job_id, with_for_update=True)
        if job is None:
            raise ResourceNotFoundError(f"job not found: {job_id}")
        if (
            job.kind == KIND_PARSE_DOCUMENT_IMPORT
            and admin_id is not None
            and job.created_by_admin_id != admin_id
        ):
            raise ResourceNotFoundError(f"job not found: {job_id}")
        if job.status in _TERMINAL:
            raise ConflictError(f"job already terminal: {job.status}")
        now = datetime.now(UTC)
        if job.status == "pending":
            job.status = "cancelled"
            job.finished_at = now
            job.lease_expires_at = None
            job.worker_id = None
            set_evaluation_terminal_reason(self._session, job, "cancelled")
            set_cloud_sync_terminal(self._session, job)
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
        created_by_admin_id: str | None = None,
        payload: dict[str, object] | None = None,
    ) -> JobRecord:
        if trace_id and trace_id.strip():
            payload = {**(payload or {}), "trace_id": trace_id.strip()}
        job = Job(
            id=str(uuid4()),
            kind=kind,
            status="pending",
            knowledge_base_id=knowledge_base_id,
            created_by_admin_id=created_by_admin_id,
            document_id=document_id,
            attempt=0,
            max_attempts=self._max_attempts,
            payload_json=payload,
        )
        self._session.add(job)
        self._session.flush()
        return self._to_record(job)

    @staticmethod
    def _to_record(job: Job, document_title: str | None = None) -> JobRecord:
        payload = job.payload_json or {}
        reparse_id = payload.get("reparse_id")
        target_revision_id = payload.get("target_revision_id")
        return JobRecord(
            id=job.id,
            kind=job.kind,
            status=job.status,
            knowledge_base_id=job.knowledge_base_id,
            document_id=job.document_id,
            document_title=document_title,
            error_message=job.error_message,
            created_at=job.created_at,
            started_at=job.started_at,
            finished_at=job.finished_at,
            attempt=int(job.attempt),
            max_attempts=int(job.max_attempts),
            cancel_requested_at=job.cancel_requested_at,
            reparse_id=reparse_id if isinstance(reparse_id, str) else None,
            target_revision_id=(
                target_revision_id if isinstance(target_revision_id, str) else None
            ),
        )
