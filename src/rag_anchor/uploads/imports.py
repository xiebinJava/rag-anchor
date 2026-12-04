"""Owned document imports and the preview produced by their durable job."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from rag_anchor.api.exceptions import DocumentImportError, ResourceNotFoundError
from rag_anchor.config import Settings
from rag_anchor.db.models import (
    REPLACEMENT_READY,
    CloudDocumentSource,
    Document,
    DocumentImport,
    DocumentRetirement,
    DocumentRevision,
    DocumentRevisionInput,
    Job,
    KnowledgeBase,
)
from rag_anchor.db.repositories import (
    SqlAlchemyDocumentRepository,
    SqlAlchemyKnowledgeBaseChunkConfigRepository,
    lock_knowledge_base,
)
from rag_anchor.documents.chunk_config import chunk_config_from_json
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.documents.models import ChunkDraft, DocumentSection, ParsedDocument
from rag_anchor.jobs.cloud_recheck import cloud_workers_ready
from rag_anchor.jobs.lease import JobLeaseLost
from rag_anchor.jobs.retry import PermanentJobError
from rag_anchor.jobs.service import JobService
from rag_anchor.sources.cloud_access import (
    RECHECK_INTERVAL,
    ApprovedBinding,
    approved_binding,
    current_source,
    epoch,
    import_access_error,
    probe,
    record_revocation,
    retire_source,
    still_current,
)
from rag_anchor.sources.cloud_docs import (
    CLOUD_SOURCE_TYPE,
    CloudDocsAdapter,
    CloudSourceError,
    CloudTarget,
)
from rag_anchor.uploads.binary import (
    SIGNATURES,
    TEXT_IMPORT_FORMATS,
    BinaryInput,
    BinaryPreview,
    canonical_digest,
    make_document_preview,
    parse_in_subprocess,
)
from rag_anchor.uploads.pdf_ocr import (
    PDF_OCR_POLICY,
    OcrResult,
    convert_pdf,
    prepare_pdf_preview,
)

if TYPE_CHECKING:
    from rag_anchor.jobs.lease import ExecutionContext

ImportState = Literal[
    "queued",
    "parsing",
    "cancel_requested",
    "preview_ready",
    "failed",
    "cancelled",
    "expired",
    "committed",
]


class ImportReceipt(BaseModel):
    document_id: str
    revision_id: str
    chunk_count: int


class ReplacementTarget(BaseModel, frozen=True):
    document_id: str
    active_revision_id: str
    ready_revision_id: str | None = None


def file_request_fingerprint(
    filename: str, title: str, source_digest: str, replacement: ReplacementTarget | None
) -> str:
    if replacement is None:
        return canonical_digest(["file", filename, title, source_digest])
    return canonical_digest(
        ["replacement", filename, source_digest, replacement.model_dump(mode="json")]
    )


class CloudPreview(BaseModel):
    target: CloudTarget
    approval_key: str
    revision: int
    checked_at: datetime


def import_state(row: DocumentImport, job: Job) -> ImportState:
    if row.receipt_json is not None:
        return "committed"
    if datetime.now(UTC) >= row.expires_at:
        return "expired"
    if row.discarded_at is not None and job.status != "running":
        return "cancelled"
    if job.status == "pending":
        return "queued"
    if job.status == "running":
        return "cancel_requested" if job.cancel_requested_at else "parsing"
    if job.status == "cancelled":
        return "cancelled"
    if job.status == "succeeded" and row.preview_fingerprint is not None:
        return "preview_ready"
    return "failed"


class DocumentImportService:
    def __init__(self, session: Session, settings: Settings) -> None:
        self.session = session
        self.settings = settings

    def require_knowledge_base(
        self, knowledge_base_id: str, *, lock: bool = False
    ) -> KnowledgeBase:
        kb = (
            lock_knowledge_base(self.session, knowledge_base_id)
            if lock
            else self.session.get(KnowledgeBase, knowledge_base_id)
        )
        if kb is None:
            raise ResourceNotFoundError("knowledge base not found")
        return kb

    def create_file(
        self,
        *,
        admin_id: str,
        knowledge_base_id: str,
        request_key: str,
        filename: str,
        title: str | None,
        content: bytes,
        trace_id: str,
        replacement: ReplacementTarget | None = None,
    ) -> DocumentImport:
        filename = PurePosixPath(filename.replace("\\", "/")).name.strip()
        file_format = PurePosixPath(filename).suffix.lower().lstrip(".")
        signature = SIGNATURES.get(file_format)
        text_replacement = (
            replacement is not None and file_format in TEXT_IMPORT_FORMATS
        )
        if (
            not filename
            or len(filename) > 512
            or any(ord(character) < 32 for character in filename)
            or (signature is None and not text_replacement)
        ):
            raise ValueError("unsupported document format")
        if not content:
            raise ValueError("empty upload content")
        if signature is not None:
            if replacement is not None and not self.settings.document_imports_enabled:
                raise DocumentImportError("import_disabled", 503)
            if not content.startswith(signature):
                raise ValueError("file signature does not match its format")
        title = (title or "").strip() or PurePosixPath(filename).stem
        if "\x00" in title:
            raise ValueError("invalid title")

        return self._enqueue(
            admin_id=admin_id,
            knowledge_base_id=knowledge_base_id,
            request_key=request_key,
            trace_id=trace_id,
            digest=file_request_fingerprint(
                filename, title, hashlib.sha256(content).hexdigest(), replacement
            ),
            file_format=file_format,
            filename=filename,
            title=title,
            content=content,
            replacement=replacement,
        )

    def create_link(
        self,
        *,
        admin_id: str,
        knowledge_base_id: str,
        request_key: str,
        binding_id: str,
        url: str,
        trace_id: str,
    ) -> DocumentImport:
        kb = self.require_knowledge_base(knowledge_base_id, lock=True)
        if not self.settings.document_imports_enabled:
            raise DocumentImportError("import_disabled", 503)
        if kb.status != "active":
            raise DocumentImportError("import_not_ready", 409)
        scope = approved_binding(self.session, self.settings, kb.id)
        if scope is None:
            raise DocumentImportError("import_disabled", 503)
        if scope.id != binding_id:
            raise DocumentImportError("source_access_revoked", 403)
        clean_url = scope.approval.clean_link(url)
        return self._enqueue(
            admin_id=admin_id,
            knowledge_base_id=knowledge_base_id,
            request_key=request_key,
            trace_id=trace_id,
            digest=canonical_digest(["link", binding_id, clean_url]),
            file_format=CLOUD_SOURCE_TYPE,
            filename="云文档",
            title="云文档",
            content=None,
            binding_id=binding_id,
            link_url=clean_url,
        )

    def _enqueue(
        self,
        *,
        admin_id: str,
        knowledge_base_id: str,
        request_key: str,
        trace_id: str,
        digest: str,
        file_format: str,
        filename: str,
        title: str,
        content: bytes | None,
        binding_id: str | None = None,
        link_url: str | None = None,
        replacement: ReplacementTarget | None = None,
    ) -> DocumentImport:
        kb = self.require_knowledge_base(knowledge_base_id, lock=True)
        if kb.status != "active":
            raise DocumentImportError("import_not_ready", 409)
        existing = self.session.scalar(
            select(DocumentImport).where(
                DocumentImport.admin_id == admin_id,
                DocumentImport.knowledge_base_id == knowledge_base_id,
                DocumentImport.request_key == request_key,
            )
        )
        if existing is not None:
            if existing.request_fingerprint != digest:
                raise DocumentImportError("request_key_conflict", 409)
            return existing
        if replacement is not None:
            target, _ = self._replacement_document(kb.id, replacement)
            title = target.title
        if binding_id is not None and not cloud_workers_ready(
            self.session, self.settings
        ):
            raise DocumentImportError("import_workers_unavailable", 503)

        config_row = SqlAlchemyKnowledgeBaseChunkConfigRepository(self.session).get(
            knowledge_base_id
        )
        config = config_row.config if config_row else self.settings.chunk_config()
        import_id = str(uuid4())
        job = JobService(self.session, max_attempts=self.settings.job_max_attempts)
        queued = job.enqueue_document_import(
            knowledge_base_id,
            import_id=import_id,
            admin_id=admin_id,
            trace_id=trace_id,
            pdf_ocr_policy=(
                PDF_OCR_POLICY
                if file_format == "pdf" and self.settings.pdf_ocr_enabled
                else None
            ),
        )
        row = DocumentImport(
            id=import_id,
            admin_id=admin_id,
            knowledge_base_id=knowledge_base_id,
            job_id=queued.id,
            request_key=request_key,
            request_fingerprint=digest,
            replacement_target_json=(
                replacement.model_dump(mode="json") if replacement else None
            ),
            file_format=file_format,
            filename=filename,
            title=title,
            size_bytes=len(content) if content is not None else 0,
            content_bytes=content,
            binding_id=binding_id,
            link_url=link_url,
            chunk_config_json=config.to_json_dict(),
            expires_at=datetime.now(UTC)
            + timedelta(seconds=self.settings.preview_ttl_seconds),
        )
        self.session.add(row)
        self.session.flush()
        return row

    def _replacement_document(
        self, knowledge_base_id: str, target: ReplacementTarget
    ) -> tuple[Document, DocumentRevision | None]:
        """Validate the replacement against the current state under the library lock."""
        document = self.session.get(
            Document, target.document_id, populate_existing=True
        )
        if document is None or document.knowledge_base_id != knowledge_base_id:
            raise ResourceNotFoundError("document not found")
        if (
            document.source_type != "upload"
            or self.session.get(DocumentRetirement, document.id, populate_existing=True)
            is not None
        ):
            raise DocumentImportError("replacement_unavailable", 409)
        if document.active_revision_id != target.active_revision_id:
            raise DocumentImportError("replacement_changed", 409)
        active = self.session.get(
            DocumentRevision, target.active_revision_id, populate_existing=True
        )
        if (
            active is None
            or active.document_id != document.id
            or active.status != "active"
        ):
            raise DocumentImportError("replacement_unavailable", 409)
        pending = SqlAlchemyDocumentRepository(
            self.session
        ).get_ready_document_revision(document.id)
        if (pending.id if pending else None) != target.ready_revision_id:
            raise DocumentImportError("replacement_changed", 409)
        if (pending is not None and pending.replacement_base_revision_id is None) or (
            self.session.scalar(
                select(DocumentRevision.id)
                .where(
                    DocumentRevision.document_id == document.id,
                    DocumentRevision.status == "ready",
                    DocumentRevision.reparse_id.is_not(None),
                    DocumentRevision.content_hash == active.content_hash,
                )
                .limit(1)
            )
            is not None
        ):
            raise DocumentImportError("replacement_pending", 409)
        return document, pending

    def find_owned_replacement(
        self,
        admin_id: str,
        knowledge_base_id: str,
        document_id: str,
        request_key: str,
    ) -> tuple[str, str]:
        row = self.session.execute(
            select(DocumentImport.id, DocumentImport.job_id).where(
                DocumentImport.admin_id == admin_id,
                DocumentImport.knowledge_base_id == knowledge_base_id,
                DocumentImport.request_key == request_key,
                DocumentImport.replacement_target_json["document_id"].as_string()
                == document_id,
            )
        ).one_or_none()
        if row is None:
            raise ResourceNotFoundError("replacement import not found")
        return row[0], row[1]

    def get_owned(self, import_id: str, admin_id: str) -> tuple[DocumentImport, Job]:
        found = self.session.execute(
            select(DocumentImport, Job)
            .join(Job, Job.id == DocumentImport.job_id)
            .where(DocumentImport.id == import_id, DocumentImport.admin_id == admin_id)
        ).one_or_none()
        if found is None:
            raise ResourceNotFoundError("document import not found")
        row, job = found
        return row, job

    def read_searchable_pdf(self, import_id: str, admin_id: str) -> bytes:
        content = self.session.scalar(
            select(DocumentImport.searchable_pdf_bytes)
            .join(Job, DocumentImport.job_id == Job.id)
            .join(KnowledgeBase, DocumentImport.knowledge_base_id == KnowledgeBase.id)
            .where(
                DocumentImport.id == import_id,
                DocumentImport.admin_id == admin_id,
                KnowledgeBase.status == "active",
                Job.status == "succeeded",
                DocumentImport.expires_at > datetime.now(UTC),
                DocumentImport.discarded_at.is_(None),
                DocumentImport.receipt_json.is_(None),
                DocumentImport.preview_fingerprint.is_not(None),
                DocumentImport.searchable_pdf_sha256.is_not(None),
            )
        )
        if content is None:
            raise ResourceNotFoundError("searchable PDF not found")
        return content

    def read_preview(
        self,
        row: DocumentImport,
        job: Job,
        *,
        verify_source: bool = True,
    ) -> BinaryPreview:
        state = import_state(row, job)
        if state == "expired":
            raise DocumentImportError("import_expired", 409)
        if (job.result_json or {}).get("failure_reason") == "source_access_revoked":
            raise DocumentImportError("source_access_revoked", 403)
        if state != "preview_ready" or row.preview_json is None:
            raise DocumentImportError("import_not_ready", 409)
        if verify_source and row.binding_id is not None:
            self._authorize_cloud_preview(row)
            if import_state(row, job) != "preview_ready":
                raise DocumentImportError("preview_stale", 409)
        return BinaryPreview.model_validate(row.preview_json)

    def _authorize_cloud_preview(self, row: DocumentImport) -> ApprovedBinding:
        import_id = row.id
        kb_id = row.knowledge_base_id
        scope = approved_binding(self.session, self.settings, kb_id)
        if scope is None or scope.id != row.binding_id or row.link_url is None:
            raise DocumentImportError("source_access_revoked", 403)
        try:
            scope.approval.clean_link(row.link_url)
        except ValueError:
            raise DocumentImportError("source_access_revoked", 403) from None
        snapshot = CloudPreview.model_validate(row.cloud_snapshot_json)
        if snapshot.approval_key != scope.key:
            raise DocumentImportError("source_access_revoked", 403)
        document_id = scope.document_id(snapshot.target)
        source = current_source(self.session, document_id)
        if (
            source is not None
            and source.revoked_at is not None
            and source.revoked_at >= snapshot.checked_at
        ):
            raise DocumentImportError("source_access_revoked", 403)
        generation = epoch(source)
        fingerprint = row.preview_fingerprint
        self.session.rollback()
        try:
            revision = probe(
                self.session, self.settings, scope, snapshot.target, generation
            )
        except CloudSourceError as exc:
            if exc.reason == "source_access_revoked":
                self._discard_revoked_preview(import_id, fingerprint)
            raise import_access_error(exc) from None
        self.require_knowledge_base(kb_id, lock=True)
        if not still_current(
            self.session, self.settings, scope, document_id, generation
        ):
            raise DocumentImportError("source_changed", 409)
        refreshed = self.session.get(DocumentImport, import_id, populate_existing=True)
        if refreshed is None or refreshed.preview_fingerprint != fingerprint:
            raise DocumentImportError("preview_stale", 409)
        if revision != snapshot.revision:
            raise DocumentImportError("source_changed", 409)
        return scope

    def _discard_revoked_preview(self, import_id: str, fingerprint: str | None) -> None:
        with Session(bind=self.session.get_bind()) as session, session.begin():
            # Use the same Job -> Import lock order as cancellation and finalization.
            job = session.scalar(
                select(Job)
                .join(DocumentImport, DocumentImport.job_id == Job.id)
                .where(DocumentImport.id == import_id)
                .with_for_update(of=Job)
            )
            row = session.get(DocumentImport, import_id, with_for_update=True)
            if (
                job is None
                or row is None
                or row.preview_fingerprint != fingerprint
                or row.receipt_json is not None
            ):
                return
            row.content_bytes = None
            row.preview_json = None
            row.preview_fingerprint = None
            row.cloud_snapshot_json = None
            row.link_url = None
            row.title = row.filename = "云文档"
            job.result_json = {"failure_reason": "source_access_revoked"}

    def _lock_import(self, owned: DocumentImport) -> tuple[DocumentImport, Job]:
        import_id = owned.id
        job = self.session.get(
            Job, owned.job_id, with_for_update=True, populate_existing=True
        )
        row = self.session.get(
            DocumentImport, import_id, with_for_update=True, populate_existing=True
        )
        if row is None or job is None:
            raise ResourceNotFoundError("document import not found")
        return row, job

    def cancel(self, import_id: str, admin_id: str) -> ImportState:
        owned, _ = self.get_owned(import_id, admin_id)
        row, job = self._lock_import(owned)
        state = import_state(row, job)
        if state == "expired":
            raise DocumentImportError("import_expired", 409)
        if state == "committed":
            raise DocumentImportError("import_not_ready", 409)
        if job.status in {"pending", "running"} and job.cancel_requested_at is None:
            JobService(self.session).cancel(job.id, admin_id=admin_id)
        row.discarded_at = row.discarded_at or datetime.now(UTC)
        row.content_bytes = None
        row.searchable_pdf_bytes = None
        row.searchable_pdf_sha256 = None
        row.preview_json = None
        row.preview_fingerprint = None
        row.link_url = None
        row.cloud_snapshot_json = None
        return import_state(row, job)

    def delete_expired(self, *, now: datetime) -> int:
        """Free payloads now and forget terminal receipts after one more day."""
        forget_before = now - timedelta(hours=24)
        terminal = {"succeeded", "failed", "cancelled"}
        candidates = self.session.execute(
            select(DocumentImport.id, DocumentImport.job_id)
            .join(Job, Job.id == DocumentImport.job_id)
            .where(
                DocumentImport.expires_at <= now,
                or_(
                    DocumentImport.content_bytes.is_not(None),
                    DocumentImport.searchable_pdf_sha256.is_not(None),
                    DocumentImport.preview_json != JSONB.NULL,
                    DocumentImport.link_url.is_not(None),
                    DocumentImport.cloud_snapshot_json.is_not(None),
                    Job.status == "pending",
                    and_(Job.status == "running", Job.cancel_requested_at.is_(None)),
                    and_(
                        DocumentImport.expires_at <= forget_before,
                        Job.status.in_(terminal),
                    ),
                ),
            )
            .order_by(DocumentImport.expires_at, DocumentImport.id)
            .limit(100)
        ).all()
        processed = 0
        for import_id, job_id in candidates:
            job = self.session.get(
                Job,
                job_id,
                with_for_update={"skip_locked": True},
                populate_existing=True,
            )
            if job is None:
                continue
            row = self.session.get(
                DocumentImport, import_id, with_for_update=True, populate_existing=True
            )
            if row is None or row.expires_at > now:
                continue
            if job.status in {"pending", "running"} and job.cancel_requested_at is None:
                JobService(self.session).cancel(job.id)
            row.content_bytes = None
            row.searchable_pdf_bytes = None
            row.searchable_pdf_sha256 = None
            row.preview_json = None
            row.link_url = None
            row.cloud_snapshot_json = None
            if row.receipt_json is None:
                row.preview_fingerprint = None
            if row.expires_at <= forget_before and job.status in terminal:
                self.session.delete(row)
            self.session.flush()
            processed += 1
        return processed

    def commit(
        self, import_id: str, admin_id: str, expected_fingerprint: str
    ) -> ImportReceipt:
        owned, owned_job = self.get_owned(import_id, admin_id)
        kb_id = owned.knowledge_base_id
        scope = None
        cloud_error = None
        if owned.receipt_json is None and owned.binding_id is not None:
            try:
                self.read_preview(owned, owned_job, verify_source=False)
                if expected_fingerprint != owned.preview_fingerprint:
                    raise DocumentImportError("preview_stale", 409)
                scope = self._authorize_cloud_preview(owned)
            except DocumentImportError as exc:
                cloud_error = exc
        kb = self.require_knowledge_base(kb_id, lock=True)
        row, job = self._lock_import(owned)
        # An identical confirmation may already have committed during the remote check.
        if row.receipt_json is not None:
            if expected_fingerprint != row.preview_fingerprint:
                raise DocumentImportError("preview_stale", 409)
            return ImportReceipt.model_validate(row.receipt_json)
        if cloud_error is not None:
            raise cloud_error
        if kb.status != "active":
            raise DocumentImportError("import_not_ready", 409)
        preview = self.read_preview(row, job, verify_source=False)
        if (
            expected_fingerprint != row.preview_fingerprint
            or expected_fingerprint != preview_fingerprint(row, preview)
        ):
            raise DocumentImportError("preview_stale", 409)
        raw = row.content_bytes
        if raw is None:
            raise DocumentImportError("import_expired", 409)
        source_digest = hashlib.sha256(raw).hexdigest()
        replacement = (
            ReplacementTarget.model_validate(row.replacement_target_json)
            if row.replacement_target_json is not None
            else None
        )
        if scope is None and row.request_fingerprint != file_request_fingerprint(
            row.filename, row.title, source_digest, replacement
        ):
            raise DocumentImportError("preview_stale", 409)
        target = None
        previous_draft = None
        if replacement is not None:
            target, previous_draft = self._replacement_document(kb.id, replacement)
        searchable_pdf = (
            row.searchable_pdf_bytes if row.searchable_pdf_sha256 is not None else None
        )
        if row.searchable_pdf_sha256 is not None and (
            preview.pdf_ocr is None
            or not preview.pdf_ocr.recognized_pages
            or searchable_pdf is None
            or hashlib.sha256(searchable_pdf).hexdigest() != row.searchable_pdf_sha256
        ):
            raise DocumentImportError("preview_stale", 409)
        if (
            preview.pdf_ocr is not None
            and preview.pdf_ocr.recognized_pages
            and searchable_pdf is None
        ):
            raise DocumentImportError("preview_stale", 409)
        config = chunk_config_from_json(row.chunk_config_json)
        snapshot = (
            CloudPreview.model_validate(row.cloud_snapshot_json)
            if scope is not None
            else None
        )
        source_url = snapshot.target.url if snapshot else f"upload://{row.id}"
        external_id = (
            scope.external_id(snapshot.target) if scope and snapshot else row.id
        )
        if target is not None:
            source_url, external_id = target.source_url, target.external_id
        parsed = ParsedDocument(
            external_id=external_id,
            title=target.title if target is not None else row.title,
            source_url=source_url,
            sections=tuple(
                DocumentSection(
                    section.heading_path,
                    section.text,
                    section.kind,
                    section.source_location,
                )
                for section in preview.sections
            ),
            content_hash=preview.content_hash,
            metadata={},
        )
        drafts = tuple(
            ChunkDraft(
                position=chunk.position,
                text=chunk.content,
                heading_path=chunk.heading_path,
                token_count=chunk.token_count,
                metadata=chunk.metadata,
                source_location=chunk.source_location,
            )
            for chunk in preview.chunks
        )
        if scope is not None and snapshot is not None:
            document_id = scope.document_id(snapshot.target)
            retirement = self.session.get(
                DocumentRetirement, document_id, populate_existing=True
            )
            if retirement is not None and job.created_at <= retirement.retired_at:
                raise DocumentImportError("source_changed", 409)
            previous_source = current_source(self.session, document_id)
            if previous_source is not None and not scope.matches(previous_source):
                retire_source(self.session, previous_source, datetime.now(UTC))
            self._restore_cloud_revision(
                document_id,
                preview.content_hash,
                config.stable_hash(),
            )
            if retirement is not None:
                self.session.delete(retirement)
                self.session.flush()
        staged = DefaultIngestionService.create(self.session, config).persist_prepared(
            kb.id,
            source_type=CLOUD_SOURCE_TYPE if snapshot else "upload",
            source_url=source_url,
            source_updated_at=None,
            parsed=parsed,
            drafts=drafts,
            new_revision_id=row.id if replacement is not None else None,
        )
        if replacement is not None:
            candidate = self.session.get(DocumentRevision, staged.revision_id)
            assert candidate is not None
            candidate.replacement_base_revision_id = replacement.active_revision_id
            candidate.status = REPLACEMENT_READY
            if previous_draft is not None:
                previous_draft.status = "inactive"
        revision_input = self.session.get(DocumentRevisionInput, staged.revision_id)
        if revision_input is None:
            revision_input = DocumentRevisionInput(
                revision_id=staged.revision_id,
                file_format=row.file_format,
                content_bytes=raw,
                searchable_pdf_bytes=searchable_pdf,
                searchable_pdf_sha256=row.searchable_pdf_sha256,
                source_digest=source_digest,
                parser_version=preview.parser_version,
                normalized_json={
                    "content_hash": preview.content_hash,
                    "sections": [
                        section.model_dump(mode="json") for section in preview.sections
                    ],
                },
            )
            if preview.pdf_ocr is not None:
                revision_input.normalized_json["pdf_ocr"] = preview.pdf_ocr.model_dump(
                    mode="json"
                )
            self.session.add(revision_input)
        elif (
            preview.pdf_ocr is not None
            and revision_input.searchable_pdf_sha256 != row.searchable_pdf_sha256
        ):
            raise DocumentImportError("preview_stale", 409)
        if scope is not None and snapshot is not None:
            revision_input.cloud_approval_key = scope.key
            revision_input.cloud_source_revision = snapshot.revision
            self._commit_cloud_source(
                scope, snapshot, staged.document_id, staged.revision_id
            )
        receipt = ImportReceipt(
            document_id=staged.document_id,
            revision_id=staged.revision_id,
            chunk_count=staged.chunk_count,
        )
        row.receipt_json = receipt.model_dump(mode="json")
        row.content_bytes = None
        row.searchable_pdf_bytes = None
        row.searchable_pdf_sha256 = None
        row.preview_json = None
        row.link_url = None
        row.cloud_snapshot_json = None
        self.session.flush()
        return receipt

    def _restore_cloud_revision(
        self, document_id: str, digest: str, config_hash: str
    ) -> None:
        existing = SqlAlchemyDocumentRepository(
            self.session
        ).find_revision_by_build_identity(document_id, digest, config_hash)
        if existing is None:
            return
        if existing.status == "purged":
            raise DocumentImportError("source_revision_purged", 409)
        if existing.status == "inactive":
            SqlAlchemyDocumentRepository(self.session).set_revision_status(
                existing.id, "ready"
            )

    def _commit_cloud_source(
        self,
        scope: ApprovedBinding,
        snapshot: CloudPreview,
        document_id: str,
        revision_id: str,
    ) -> None:
        self.session.execute(
            update(DocumentRevision)
            .where(
                DocumentRevision.document_id == document_id,
                DocumentRevision.id != revision_id,
                DocumentRevision.status == "ready",
            )
            .values(status="inactive")
        )
        now = datetime.now(UTC)
        source = current_source(self.session, document_id)
        if source is None:
            source = CloudDocumentSource(document_id=document_id, generation=0)
            self.session.add(source)
        source.generation += 1
        source.binding_id = scope.id
        source.approval_key = scope.key
        source.object_id = snapshot.target.object_id
        source.node_id = snapshot.target.node_id
        source.remote_revision = snapshot.revision
        source.allowed = True
        source.last_checked_at = now
        source.next_check_at = now + RECHECK_INTERVAL
        source.check_outcome = "allowed"
        source.check_job_id = None


def preview_fingerprint(row: DocumentImport, preview: BinaryPreview) -> str:
    return canonical_digest(
        [
            row.request_fingerprint,
            row.chunk_config_json,
            preview.model_dump(mode="json", exclude=preview.omitted_fields),
            *([row.cloud_snapshot_json] if row.binding_id is not None else []),
            *([PDF_OCR_POLICY, row.searchable_pdf_sha256] if preview.pdf_ocr else []),
        ]
    )


def run_document_import(
    session: Session, job: Job, settings: Settings, execution: ExecutionContext | None
) -> None:
    from rag_anchor.jobs.runner import JobCancelled

    if execution is None:
        raise PermanentJobError("document import requires an independent worker")
    payload = job.payload_json or {}
    import_id = payload.get("import_id")
    if not isinstance(import_id, str):
        raise PermanentJobError("document import not found")
    job_id, attempt = job.id, job.attempt
    row = session.get(DocumentImport, import_id)
    if row is None or row.job_id != job_id:
        raise PermanentJobError("document import not found")
    if datetime.now(UTC) >= row.expires_at or row.discarded_at is not None:
        raise JobCancelled()
    cloud_data = None
    searchable_pdf = None
    if row.binding_id is not None:
        cloud_data, preview, raw = _prepare_cloud_preview(
            session, settings, row, execution
        )
    else:
        raw = row.content_bytes
        if raw is None:
            raise JobCancelled()
        spec = BinaryInput.model_validate(
            {
                "import_id": row.id,
                "file_format": row.file_format,
                "title": row.title,
                "chunk_config": row.chunk_config_json,
                "size_bytes": row.size_bytes,
                "filename": row.filename,
            }
        )
        expires_at = row.expires_at
        session.rollback()
        if (
            spec.file_format == "pdf"
            and payload.get("pdf_ocr_policy") == PDF_OCR_POLICY
        ):
            preview, searchable_pdf = _prepare_auto_pdf(
                session,
                spec,
                raw,
                expires_at=expires_at,
                settings=settings,
                execution=execution,
            )
        else:
            preview = parse_in_subprocess(spec, raw, checkpoint=execution.checkpoint)
    claimed = session.get(Job, job_id, with_for_update=True, populate_existing=True)
    if (
        claimed is None
        or claimed.status != "running"
        or claimed.worker_id != execution.worker_id
        or claimed.attempt != attempt
        or claimed.lease_expires_at is None
        or claimed.lease_expires_at <= datetime.now(UTC)
    ):
        raise JobLeaseLost("document import lost its lease")
    row = session.get(
        DocumentImport, import_id, with_for_update=True, populate_existing=True
    )
    if (
        row is None
        or datetime.now(UTC) >= row.expires_at
        or row.discarded_at is not None
        or claimed.cancel_requested_at is not None
    ):
        raise JobCancelled()
    if cloud_data is not None:
        cloud, title = cloud_data
        row.title = title
        row.filename = title
        row.size_bytes = len(raw)
        row.content_bytes = raw
        row.cloud_snapshot_json = cloud.model_dump(mode="json")
    row.searchable_pdf_bytes = searchable_pdf
    row.searchable_pdf_sha256 = (
        hashlib.sha256(searchable_pdf).hexdigest()
        if searchable_pdf is not None
        else None
    )
    row.preview_json = preview.model_dump(mode="json", exclude=preview.omitted_fields)
    row.preview_fingerprint = preview_fingerprint(row, preview)


def _prepare_auto_pdf(
    session: Session,
    spec: BinaryInput,
    raw: bytes,
    *,
    expires_at: datetime,
    settings: Settings,
    execution: ExecutionContext,
) -> tuple[BinaryPreview, bytes | None]:
    from rag_anchor.jobs.runner import JobCancelled

    def checkpoint() -> None:
        if datetime.now(UTC) >= expires_at:
            raise JobCancelled()
        execution.checkpoint()

    def recognize(pages: tuple[int, ...]) -> OcrResult:
        checkpoint()
        claimed = execution.lock_claim(session)
        claimed.result_json = {
            "processing_phase": "ocr",
            "processing_attempt": claimed.attempt,
        }
        session.commit()
        return convert_pdf(
            settings.pdf_ocr_socket,
            raw,
            pages,
            timeout_seconds=(expires_at - datetime.now(UTC)).total_seconds(),
            checkpoint=checkpoint,
        )

    return prepare_pdf_preview(spec, raw, recognize=recognize, checkpoint=checkpoint)


def _prepare_cloud_preview(
    session: Session,
    settings: Settings,
    row: DocumentImport,
    execution: ExecutionContext,
) -> tuple[tuple[CloudPreview, str], BinaryPreview, bytes]:
    import_id, kb_id = row.id, row.knowledge_base_id
    chunk_config = dict(row.chunk_config_json)
    scope = approved_binding(session, settings, kb_id)
    if scope is None or scope.id != row.binding_id or row.link_url is None:
        raise CloudSourceError("source_access_revoked")
    try:
        url = scope.approval.clean_link(row.link_url)
    except ValueError:
        raise CloudSourceError("source_access_revoked") from None
    session.rollback()
    with settings.cloud_docs_factory(
        scope.config, scope.approval, checkpoint=execution.checkpoint
    ) as client:
        try:
            target = client.resolve(url)
        except CloudSourceError as exc:
            if exc.reason == "source_out_of_scope":
                _recheck_rejected_cloud_link(
                    session, settings, scope, client, url, exc.target, execution
                )
            raise
        document_id = scope.document_id(target)
        generation = epoch(current_source(session, document_id))
        session.rollback()
        try:
            snapshot = client.read(target)
        except CloudSourceError as exc:
            if exc.reason == "source_access_revoked":
                execution.checkpoint()
                record_revocation(
                    session,
                    settings,
                    scope,
                    target,
                    generation,
                    execution=execution,
                )
            raise
    cloud = CloudPreview(
        target=target,
        approval_key=scope.key,
        revision=snapshot.revision,
        checked_at=datetime.now(UTC),
    )
    preview = make_document_preview(
        import_id=import_id,
        title=snapshot.title,
        chunk_config=chunk_config,
        sections=snapshot.sections,
        parser_version="cloud_docs:1",
        warnings=list(snapshot.warnings),
    )
    raw = json.dumps(
        [section.model_dump(mode="json") for section in preview.sections],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    DocumentImportService(session, settings).require_knowledge_base(kb_id, lock=True)
    if not still_current(session, settings, scope, document_id, generation):
        raise CloudSourceError("source_changed")
    return (cloud, snapshot.title), preview, raw


def _recheck_rejected_cloud_link(
    session: Session,
    settings: Settings,
    scope: ApprovedBinding,
    client: CloudDocsAdapter,
    url: str,
    resolved: CloudTarget | None,
    execution: ExecutionContext,
) -> None:
    if resolved is not None:
        identity = (
            CloudDocumentSource.node_id == resolved.node_id,
            CloudDocumentSource.object_id == resolved.object_id,
        )
    else:
        _, kind, token = urlsplit(url).path.split("/")
        column = (
            CloudDocumentSource.node_id
            if kind == "wiki"
            else CloudDocumentSource.object_id
        )
        identity = (column == token,)
    matches = session.scalars(
        select(CloudDocumentSource)
        .where(
            CloudDocumentSource.binding_id == scope.id,
            CloudDocumentSource.approval_key == scope.key,
            CloudDocumentSource.allowed.is_(True),
            *identity,
        )
        .limit(2)
    ).all()
    if len(matches) != 1:
        session.rollback()
        return
    target, generation = scope.target(matches[0]), matches[0].generation
    session.rollback()
    try:
        client.inspect(target)
    except CloudSourceError as exc:
        if exc.reason == "source_access_revoked":
            execution.checkpoint()
            record_revocation(
                session, settings, scope, target, generation, execution=execution
            )
