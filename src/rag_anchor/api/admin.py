"""Admin HTTP routes for knowledge bases and documents."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from typing import Annotated, Literal
from unicodedata import category, normalize

from fastapi import APIRouter, Depends, File, Form, Path, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    StringConstraints,
    field_validator,
)
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from rag_anchor.admin.service import (
    AdminCatalogService,
    ChunkConfigView,
    ChunkSummary,
    DocumentReparseStatus,
    DocumentSummary,
    IndexVersionSummary,
    KnowledgeBaseSummary,
    PreviewView,
    SourceBindingRecord,
    UploadedDocumentView,
)
from rag_anchor.api.errors import ValidationErrorData
from rag_anchor.api.exceptions import DocumentImportError, ResourceNotFoundError
from rag_anchor.api.response import ResponseResult
from rag_anchor.api.response import ensure_trace_id as _ensure_trace_id
from rag_anchor.db.models import Admin, Job, SyncRun
from rag_anchor.documents.chunk_config import ChunkConfig
from rag_anchor.jobs.cloud_recheck import cloud_workers_ready
from rag_anchor.jobs.health import (
    WorkerActivity,
    WorkerQueueHealth,
    WorkerRole,
    active_workers,
    queue_health,
)
from rag_anchor.jobs.service import DocumentIndexRejection, JobRecord, JobService
from rag_anchor.rag.hybrid_retrieval import HYBRID_RETRIEVER_VERSION
from rag_anchor.rag.readiness import check_readiness
from rag_anchor.sources.cloud_access import approved_binding, require_retrieval_scope
from rag_anchor.sources.cloud_docs_config import CloudLinkType
from rag_anchor.sync.models import SyncRunRecord
from rag_anchor.sync.service import SyncService
from rag_anchor.uploads.binary import SIGNATURES, PdfOcrSummary, PreviewChunk
from rag_anchor.uploads.imports import (
    CloudPreview,
    DocumentImportService,
    ImportReceipt,
    ImportState,
    ReplacementTarget,
    import_state,
)
from rag_anchor.uploads.pdf_ocr import PDF_CONTENT_TYPE

logger = logging.getLogger("rag_anchor.api.admin")

_UPLOAD_READ_CHUNK_BYTES = 64 * 1024
# Form-field limits for multipart preview create (match CommitPreviewRequest).
PREVIEW_TITLE_MAX_LENGTH = 512
PREVIEW_SOURCE_URL_MAX_LENGTH = 2048
_MAX_DOCUMENT_INDEX_BATCH = 20
_BATCH_IDENTIFIER_PATTERN = r"^[^\x00]+$"
# Request-body overhead above preview_max_bytes for multipart framing + sibling
# fields. Enforced at the ASGI middleware / gateway — not treated as file size.
PREVIEW_MULTIPART_BODY_OVERHEAD_BYTES = 1 * 1024 * 1024
_CHUNK_SIZE_FIELDS = ("target_tokens", "overlap_tokens", "min_tokens", "max_tokens")
_EXACT_CHUNK_SIZES_DESCRIPTION = (
    "Exact decimal strings for chunk sizes beyond JavaScript's safe integer range."
)


def _exact_chunk_sizes(config: dict[str, object] | None) -> dict[str, str] | None:
    if config is None:
        return None
    return {
        key: str(size)
        for key in _CHUNK_SIZE_FIELDS
        if isinstance(size := config.get(key), int) and size >= 2**53
    } or None


def _preview_size_error(max_bytes: int) -> RequestValidationError:
    return RequestValidationError(
        [
            {
                "loc": ["body", "file"],
                "msg": f"upload exceeds max size of {max_bytes} bytes",
                "type": "value_error",
            }
        ]
    )


def _preview_field_length_error(field: str, max_length: int) -> RequestValidationError:
    return RequestValidationError(
        [
            {
                "loc": ["body", field],
                "msg": f"{field} exceeds max length of {max_length}",
                "type": "value_error",
            }
        ]
    )


def _validate_preview_form_fields(*, title: str | None, source_url: str | None) -> None:
    """Reject oversize title/source_url independently of file size."""

    if title is not None and len(title) > PREVIEW_TITLE_MAX_LENGTH:
        raise _preview_field_length_error("title", PREVIEW_TITLE_MAX_LENGTH)
    if source_url is not None and len(source_url) > PREVIEW_SOURCE_URL_MAX_LENGTH:
        raise _preview_field_length_error("source_url", PREVIEW_SOURCE_URL_MAX_LENGTH)


async def read_upload_capped(
    file: UploadFile,
    *,
    max_bytes: int,
) -> bytes:
    """Read only the file part, aborting when file bytes exceed ``max_bytes``.

    Whole-request Content-Length is intentionally ignored here: sibling form
    fields can inflate the request size without the file being oversize. Request
    body limits belong at the gateway / ASGI middleware; this helper only caps
    the UploadFile stream and drops retained chunks on overflow.
    """

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_UPLOAD_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            # Drop any retained chunks so the oversize body is not kept in memory.
            chunks.clear()
            raise _preview_size_error(max_bytes)
        chunks.append(chunk)
    return b"".join(chunks)


# Explicit OpenAPI error contracts for admin/job/sync/ops routes.
ADMIN_UNAUTHORIZED_RESPONSE: dict[int | str, dict[str, object]] = {
    401: {
        "model": ResponseResult[None],
        "description": "Admin authentication required",
    },
}
ADMIN_NOT_FOUND_RESPONSE: dict[int | str, dict[str, object]] = {
    404: {
        "model": ResponseResult[None],
        "description": "Resource not found",
    },
}
ADMIN_VALIDATION_RESPONSE: dict[int | str, dict[str, object]] = {
    422: {
        "model": ResponseResult[ValidationErrorData],
        "description": "Request validation error",
    },
}
ADMIN_PAYLOAD_TOO_LARGE_RESPONSE: dict[int | str, dict[str, object]] = {
    413: {
        "model": ResponseResult[ValidationErrorData],
        "description": "Request body exceeds size limit",
    },
}
ADMIN_CONFLICT_RESPONSE: dict[int | str, dict[str, object]] = {
    409: {
        "model": ResponseResult[None],
        "description": "Conflict with current resource state",
    },
}


# Synthetic OpenAPI examples / shared list Query docs (Task 3 catalog APIs).
_SYNTHETIC_KB_ID = "kb_example_acme"
_SYNTHETIC_JOB_ID = "job_example_0001"
_SYNTHETIC_DOC_ID = "doc_example_handbook"
_SYNTHETIC_INDEX_ID = "idx_example_v1"
_SYNTHETIC_TRACE_ID = "trace_example_0001"

_OFFSET_QUERY = Query(
    0,
    ge=0,
    description="Zero-based result offset. Must be >= 0.",
    examples=[0],
)
_LIMIT_QUERY = Query(
    50,
    ge=1,
    le=100,
    description="Page size. Default 50; maximum 100.",
    examples=[50],
)
_KB_PATH = Path(
    ...,
    description="Knowledge base id.",
    examples=[_SYNTHETIC_KB_ID],
)

_DOC_STATUS_QUERY = Query(
    None,
    description=(
        "Filter by the document's active_revision_status "
        "(pending, ready, active, failed, inactive, purged). "
        "Inactive includes deactivated documents. "
        "Purged includes soft-deleted documents. "
        "Pass an empty string (status=) to match documents with no active revision. "
        "Soft-deleted documents are never implied by status; set "
        "include_soft_deleted=true explicitly to include them."
    ),
    examples=["active"],
)
_INCLUDE_SOFT_DELETED_QUERY = Query(
    False,
    description=(
        "When true, include soft-deleted documents (all revisions purged and no "
        "active pointer). Independent of status; empty status= alone does not "
        "include soft-deleted rows."
    ),
    examples=[False],
)
_DOC_QUERY_QUERY = Query(
    None,
    description="Case-insensitive substring match against document title.",
    examples=["handbook"],
)
_INDEX_STATUS_QUERY = Query(
    None,
    description=(
        "Optional IndexVersion status filter (for example active or superseded)."
    ),
    examples=["active"],
)
_JOB_KB_QUERY = Query(
    None,
    description="Optional knowledge_base_id filter.",
    examples=[_SYNTHETIC_KB_ID],
)
_JOB_KIND_QUERY = Query(
    None,
    description=(
        "Optional job kind filter: reindex_knowledge_base, reindex_document, "
        "publish_document_index, or sync_knowledge_base."
    ),
    examples=["sync_knowledge_base"],
)
_JOB_STATUS_QUERY = Query(
    None,
    description=(
        "Optional job status filter: pending, running, succeeded, failed, or cancelled."
    ),
    examples=["failed"],
)


def _openapi_example_response(
    example_name: str,
    summary: str,
    value: dict[str, object],
) -> dict[int | str, dict[str, object]]:
    """Attach a synthetic 200 example without replacing response_model schema."""

    return {
        200: {
            "content": {
                "application/json": {
                    "examples": {
                        example_name: {
                            "summary": summary,
                            "value": value,
                        }
                    }
                }
            }
        }
    }


class CreateKnowledgeBaseRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str = Field(default="", max_length=2000)


class KnowledgeBaseData(BaseModel):
    id: str
    name: str
    description: str
    status: str
    active_index_version_id: str | None
    document_count: int
    chunk_count: Annotated[
        int | None,
        Field(description="Chunk count across documents' current active revisions."),
    ] = None
    token_count: int | None = Field(
        default=None,
        description="Token count across chunks in current document revisions.",
    )
    created_at: datetime


def _normalize_document_tag(value: str) -> str:
    tag = normalize("NFKC", value).strip().casefold()
    if (
        not 1 <= len(tag) <= 40
        or "," in tag
        or any(category(char).startswith("C") for char in tag)
    ):
        raise ValueError("invalid document tag")
    return tag


DocumentTag = Annotated[
    str,
    StringConstraints(min_length=1, max_length=40),
    AfterValidator(_normalize_document_tag),
]


class UpdateDocumentTagsRequest(BaseModel):
    tags: list[DocumentTag] = Field(max_length=12)
    expected_tags: list[DocumentTag] = Field(max_length=12)

    @field_validator("tags", "expected_tags")
    @classmethod
    def unique_tags(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("duplicate document tags")
        return values


class DocumentTagConflictData(BaseModel):
    reason: Literal["document_tags_changed", "document_tags_unavailable"]


class DocumentData(BaseModel):
    id: str
    knowledge_base_id: str
    title: str
    source_type: str
    external_id: str
    source_url: str
    tags: list[str] = Field(default_factory=list)
    active_revision_id: str | None
    active_revision_status: str | None
    ready_revision_id: str | None = Field(
        default=None,
        description="Newest ordinary revision waiting for index publication.",
    )
    updated_at: datetime
    retirement_status: Literal["inactive", "soft_deleted"] | None = Field(
        default=None,
        description="Document retirement state derived from its revisions.",
    )


class RevisionData(BaseModel):
    id: str
    status: str
    content_hash: str
    chunk_count: int
    created_at: datetime
    chunk_config_hash: str
    chunk_config_json: dict[str, object] | None = None
    exact_chunk_sizes: dict[str, str] | None = Field(
        default=None, description=_EXACT_CHUNK_SIZES_DESCRIPTION
    )
    config_replayable: bool
    reparse_id: str | None = None
    has_searchable_pdf: bool | None = None


class CitationLocationData(BaseModel):
    knowledge_base_id: str
    document_id: str
    revision_id: str
    chunk_id: str
    position: int


class ChunkData(BaseModel):
    id: str
    revision_id: str
    position: int
    content: str
    token_count: int
    metadata: dict[str, object]


class RevisionChunksData(BaseModel):
    revision_id: str
    total: int
    offset: int
    limit: int
    items: list[ChunkData]


class DocumentDetailData(BaseModel):
    document: DocumentData
    revisions: list[RevisionData]
    active_index_version_id: str | None
    active_index_status: str | None
    reparse_status: DocumentReparseStatus | None = None


class ReparseDocumentRequest(BaseModel):
    expected_active_revision_id: str = Field(min_length=1, max_length=128)
    expected_chunk_config_hash: str = Field(min_length=1, max_length=128)


class ReparsedDocumentData(BaseModel):
    document_id: str
    revision_id: str
    chunk_count: int
    status: Literal["ready"]
    reparse_id: str


class WithdrawnReparseData(BaseModel):
    revision_id: str
    status: Literal["inactive"]


class ReindexKnowledgeBaseRequest(BaseModel):
    reparse_id: str = Field(min_length=1, max_length=36)


class PublishDocumentIndexRequest(BaseModel):
    revision_id: str = Field(min_length=1, max_length=128)


BatchIdentifier = Annotated[
    str,
    StringConstraints(min_length=1, max_length=128, pattern=_BATCH_IDENTIFIER_PATTERN),
]
_BATCH_KB_PATH = Path(min_length=1, max_length=128, pattern=_BATCH_IDENTIFIER_PATTERN)


class DocumentIndexTarget(BaseModel):
    document_id: BatchIdentifier
    revision_id: BatchIdentifier


class PublishDocumentIndexesRequest(BaseModel):
    targets: list[DocumentIndexTarget] = Field(
        min_length=1, max_length=_MAX_DOCUMENT_INDEX_BATCH
    )

    @field_validator("targets")
    @classmethod
    def unique_documents(
        cls, targets: list[DocumentIndexTarget]
    ) -> list[DocumentIndexTarget]:
        if len({target.document_id for target in targets}) != len(targets):
            raise ValueError("document IDs must be unique")
        return targets


class DocumentIndexSubmissionData(DocumentIndexTarget):
    job_id: str | None
    error: DocumentIndexRejection | None


class DocumentIndexSubmissionsData(BaseModel):
    items: list[DocumentIndexSubmissionData]


class DocumentListData(BaseModel):
    total: int
    offset: int
    limit: int
    requested_tag: str | None = Field(
        default=None, description="Original tag filter received in the request."
    )
    applied_tag: str | None = Field(
        default=None, description="Normalized tag applied by the server."
    )
    items: list[DocumentData]


class IndexVersionData(BaseModel):
    id: str
    knowledge_base_id: str
    embedding_version: str
    model_key: str
    chunk_config_hash: str
    status: str
    created_at: datetime


class IndexVersionListData(BaseModel):
    total: int
    offset: int
    limit: int
    items: list[IndexVersionData]


class ChunkConfigData(BaseModel):
    chunk_config: dict[str, object]
    chunk_config_hash: str
    exact_chunk_sizes: dict[str, str] | None = Field(
        default=None, description=_EXACT_CHUNK_SIZES_DESCRIPTION
    )
    updated_by: str | None = None
    updated_at: datetime | None = None


class UpdateChunkConfigRequest(BaseModel):
    target_tokens: int = Field(gt=0)
    overlap_tokens: int = Field(gt=0)
    min_tokens: int = Field(gt=0)
    max_tokens: int = Field(gt=0)
    strategy: str = Field(default="structure", min_length=1)


class SourceBindingItem(BaseModel):
    source_type: str = Field(min_length=1, max_length=64)
    source_space_id: str = Field(min_length=1, max_length=512)
    source_root_id: str | None = Field(default=None, max_length=512)
    enabled: bool = True


class SourceBindingData(BaseModel):
    id: str
    knowledge_base_id: str
    source_type: str
    source_space_id: str
    source_root_id: str | None
    enabled: bool
    created_at: datetime
    updated_at: datetime


class ReplaceSourceBindingsRequest(BaseModel):
    bindings: list[SourceBindingItem] = Field(default_factory=list[SourceBindingItem])


class SyncRunData(BaseModel):
    id: str
    knowledge_base_id: str
    binding_id: str
    job_id: str | None
    status: str
    cursor: str | None
    started_at: datetime
    finished_at: datetime | None
    success_count: int
    skip_count: int
    fail_count: int
    error_message: str | None


class JobData(BaseModel):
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


def _job_data(item: JobRecord) -> JobData:
    return JobData(
        id=item.id,
        kind=item.kind,
        status=item.status,
        knowledge_base_id=item.knowledge_base_id,
        document_id=item.document_id,
        document_title=item.document_title,
        error_message=item.error_message,
        created_at=item.created_at,
        started_at=item.started_at,
        finished_at=item.finished_at,
        attempt=item.attempt,
        max_attempts=item.max_attempts,
        cancel_requested_at=item.cancel_requested_at,
        reparse_id=item.reparse_id,
        target_revision_id=item.target_revision_id,
    )


class DocumentIndexJobData(BaseModel):
    job: JobData
    title: str | None


class DocumentIndexJobsData(BaseModel):
    items: list[DocumentIndexJobData]


class JobListData(BaseModel):
    total: int
    offset: int
    limit: int
    items: list[JobData]


class OpsWorkerData(WorkerActivity):
    """One worker record in the management operations response."""


class OpsJobSummary(BaseModel):
    id: str
    kind: str
    status: str
    knowledge_base_id: str
    attempt: int
    error_message: str | None
    created_at: datetime
    finished_at: datetime | None
    created_by_username: str | None = None


class OpsSyncRunSummary(BaseModel):
    id: str
    knowledge_base_id: str
    binding_id: str
    status: str
    success_count: int
    fail_count: int
    started_at: datetime
    finished_at: datetime | None
    error_message: str | None


class OpsReadySummary(BaseModel):
    """Mirror of GET /ready for the ops overview."""

    status: str
    code: int
    msg: str
    http_status: int


class OpsStatusData(BaseModel):
    db_ok: bool
    ready: OpsReadySummary
    workers: list[OpsWorkerData]
    queues: dict[WorkerRole, WorkerQueueHealth]
    recent_jobs: list[OpsJobSummary]
    recent_sync_runs: list[OpsSyncRunSummary]
    generated_at: datetime


class PreviewChunkData(BaseModel):
    position: int
    content: str
    token_count: int
    heading_path: list[str]
    structure_type: str


class PreviewData(BaseModel):
    preview_id: str
    expires_at: datetime
    knowledge_base_id: str
    filename: str
    title: str
    size_bytes: int
    content_hash: str
    chunk_config: dict[str, object]
    chunk_config_hash: str
    chunk_count: int
    token_count: int
    warnings: list[str]
    chunks: list[PreviewChunkData]


class UpdatePreviewConfigRequest(BaseModel):
    target_tokens: int = Field(gt=0)
    overlap_tokens: int = Field(gt=0)
    min_tokens: int = Field(gt=0)
    max_tokens: int = Field(gt=0)
    strategy: str = Field(default="structure", min_length=1)


class CommitPreviewRequest(BaseModel):
    content_hash: str = Field(min_length=1, max_length=128)
    chunk_config_hash: str = Field(min_length=1, max_length=128)
    title: str | None = Field(default=None, max_length=512)
    source_url: str | None = Field(default=None, max_length=2048)


class UploadedDocumentData(BaseModel):
    document_id: str
    revision_id: str
    knowledge_base_id: str
    source_type: str
    external_id: str
    title: str
    source_url: str
    content_hash: str
    chunk_config_hash: str
    chunk_count: int
    status: str


class PreviewDeletedData(BaseModel):
    preview_id: str
    deleted: bool = True


class RetrievalInspectRequest(BaseModel):
    """Admin retrieval diagnostics request."""

    question: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=3, ge=1, le=5)
    candidate_k: int = Field(
        default=20,
        ge=1,
        le=50,
        description=(
            "Per-child retriever candidate limit. Hybrid passes "
            "max(top_k, candidate_k) to each child; total_candidates is the "
            "deduplicated fused count. Default 20; range 1..50."
        ),
    )
    knowledge_base_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Optional KB scope; defaults to the configured default KB",
    )

    @field_validator("question")
    @classmethod
    def question_must_contain_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("question must contain non-whitespace text")
        return value


class DiagnosticCitationData(BaseModel):
    document_id: str
    revision_id: str
    title: str
    source_url: str
    chunk_id: str
    position: int
    snippet: str


class DiagnosticItemData(BaseModel):
    """One fused retrieval candidate (no channel scores)."""

    document_id: str
    revision_id: str
    title: str
    source_url: str
    chunk_id: str
    position: int
    snippet: str
    score: float
    rank: int
    cited: bool


class RetrievalInspectData(BaseModel):
    answer: str | None
    citations: list[DiagnosticCitationData]
    no_answer: bool
    items: list[DiagnosticItemData]
    retriever_version: str
    total_candidates: int
    no_match: bool
    candidate_k: int
    top_k: int
    latency_ms: float
    embedding_provider: str | None
    embedding_model_key: str | None
    embedding_version: str | None


class ImportErrorData(BaseModel):
    reason: str


class ImportLinkBindingData(BaseModel):
    binding_id: str
    link_types: tuple[CloudLinkType, ...]


class ImportCapabilitiesData(BaseModel):
    file_formats: list[str]
    max_file_bytes: int
    link_bindings: tuple[ImportLinkBindingData, ...] = ()
    pdf_ocr_enabled: bool | None = None


class ImportAcceptedData(BaseModel):
    import_id: str
    job_id: str


class ImportStatusData(ImportAcceptedData):
    status: ImportState
    knowledge_base_id: str
    filename: str
    title: str
    size_bytes: int
    expires_at: datetime
    failure_reason: str | None = None
    chunk_config: dict[str, object] | None = None
    preview_fingerprint: str | None = None
    chunk_count: int | None = None
    token_count: int | None = None
    warnings: list[str] = Field(default_factory=list)
    receipt: ImportReceipt | None = None
    source_url: str | None = None
    input_type: Literal["file", "link"] = "file"
    replacement: ReplacementTarget | None = None
    processing_phase: Literal["ocr"] | None = None
    pdf_ocr: PdfOcrSummary | None = None
    has_searchable_pdf: bool | None = None


class CancelImportData(BaseModel):
    status: ImportState


class CreateLinkImportRequest(BaseModel):
    knowledge_base_id: str = Field(min_length=1, max_length=128)
    request_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    binding_id: str = Field(min_length=1, max_length=128)
    url: str = Field(min_length=1, max_length=2048)


class CommitImportRequest(BaseModel):
    preview_fingerprint: str = Field(min_length=64, max_length=64)


class ImportChunksData(BaseModel):
    total: int
    offset: int
    limit: int
    items: list[PreviewChunk]


_IMPORT_READ_ERRORS = (
    ADMIN_UNAUTHORIZED_RESPONSE | ADMIN_NOT_FOUND_RESPONSE | ADMIN_VALIDATION_RESPONSE
)
_PDF_DOWNLOAD_RESPONSES: dict[int | str, dict[str, object]] = {
    **_IMPORT_READ_ERRORS,
    503: {
        "model": ResponseResult[None],
        "description": "Database unavailable (50301)",
    },
    200: {
        "description": "Authorized searchable PDF attachment",
        "content": {
            PDF_CONTENT_TYPE: {"schema": {"type": "string", "format": "binary"}}
        },
    },
}
_IMPORT_CONFLICT: dict[int | str, dict[str, object]] = {
    409: {
        "model": ResponseResult[ImportErrorData],
        "description": "The import request or state has changed",
    },
}
_IMPORT_ACCESS_ERRORS: dict[int | str, dict[str, object]] = {
    403: {
        "model": ResponseResult[ImportErrorData],
        "description": "Source access was revoked or is outside the approved scope",
    },
    503: {
        "model": ResponseResult[ImportErrorData],
        "description": "The source or import capability is unavailable",
    },
}
_IMPORT_CREATE_ERRORS = (
    _IMPORT_READ_ERRORS
    | _IMPORT_CONFLICT
    | _IMPORT_ACCESS_ERRORS
    | {
        413: {
            "model": ResponseResult[ValidationErrorData | ImportErrorData],
            "description": "File or multipart request exceeds the upload limit",
        },
    }
)


def _pdf_attachment(content: bytes) -> Response:
    return Response(
        content,
        media_type=PDF_CONTENT_TYPE,
        headers={
            "Content-Disposition": 'attachment; filename="searchable.pdf"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def create_admin_router(
    require_admin: Callable[..., Generator[Admin, None, None]],
    *,
    submit_job: Callable[[str], None],
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

    def _service(request: Request) -> AdminCatalogService:
        session: Session = request.state.db_session
        return AdminCatalogService(session, settings=request.app.state.settings)

    def _close(request: Request, *, commit: bool) -> None:
        session: Session | None = getattr(request.state, "db_session", None)
        if session is None:
            return
        request.state.db_session = None
        try:
            if commit:
                session.commit()
            else:
                session.rollback()
        except Exception:
            try:
                session.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise
        finally:
            session.close()

    def _audit(
        request: Request,
        admin: Admin,
        *,
        action: str,
        resource_type: str,
        resource_id: str,
        latency_ms: float | None = None,
        outcome: dict[str, object] | None = None,
    ) -> None:
        extra: dict[str, object] = {
            "admin_id": admin.id,
            "action": action,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "trace_id": _ensure_trace_id(request),
        }
        if latency_ms is not None:
            extra["latency_ms"] = latency_ms
        if outcome is not None:
            extra["outcome"] = outcome
        logger.info("admin_action", extra=extra)

    def _kb_data(item: KnowledgeBaseSummary) -> KnowledgeBaseData:
        return KnowledgeBaseData(
            id=item.id,
            name=item.name,
            description=item.description,
            status=item.status,
            active_index_version_id=item.active_index_version_id,
            document_count=item.document_count,
            chunk_count=item.chunk_count,
            token_count=item.token_count,
            created_at=item.created_at,
        )

    def _doc_data(item: DocumentSummary) -> DocumentData:
        return DocumentData(
            id=item.id,
            knowledge_base_id=item.knowledge_base_id,
            title=item.title,
            source_type=item.source_type,
            external_id=item.external_id,
            source_url=item.source_url,
            tags=list(item.tags),
            active_revision_id=item.active_revision_id,
            active_revision_status=item.active_revision_status,
            ready_revision_id=item.ready_revision_id,
            updated_at=item.updated_at,
            retirement_status=item.retirement_status,
        )

    @router.get(
        "/knowledge-bases",
        response_model=ResponseResult[list[KnowledgeBaseData]],
        summary="List knowledge bases",
        responses=ADMIN_UNAUTHORIZED_RESPONSE,
    )
    def list_knowledge_bases(
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[list[KnowledgeBaseData]]:
        del admin
        try:
            items = _service(request).list_knowledge_bases()
            data = [_kb_data(item) for item in items]
        finally:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.post(
        "/knowledge-bases",
        response_model=ResponseResult[KnowledgeBaseData],
        summary="Create a knowledge base",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | ADMIN_CONFLICT_RESPONSE
        ),
    )
    def create_knowledge_base(
        body: CreateKnowledgeBaseRequest,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[KnowledgeBaseData]:
        try:
            started = time.perf_counter()
            item = _service(request).create_knowledge_base(
                name=body.name,
                description=body.description,
            )
            _audit(
                request,
                admin,
                action="create",
                resource_type="knowledge_base",
                resource_id=item.id,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
            data = _kb_data(item)
            _close(request, commit=True)
        except ValueError as exc:
            _close(request, commit=False)
            raise RequestValidationError(
                [{"loc": ["body"], "msg": str(exc), "type": "value_error"}]
            ) from exc
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.get(
        "/knowledge-bases/{knowledge_base_id}",
        response_model=ResponseResult[KnowledgeBaseData],
        summary="Get a knowledge base by id",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | _openapi_example_response(
                "synthetic",
                "Synthetic knowledge base",
                {
                    "code": 10000,
                    "msg": "success",
                    "trace_id": _SYNTHETIC_TRACE_ID,
                    "data": {
                        "id": _SYNTHETIC_KB_ID,
                        "name": "Acme Knowledge Base",
                        "status": "active",
                        "active_index_version_id": _SYNTHETIC_INDEX_ID,
                        "document_count": 3,
                        "created_at": "2026-11-05T00:00:00Z",
                    },
                },
            )
        ),
    )
    def get_knowledge_base(
        knowledge_base_id: Annotated[str, _KB_PATH],
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[KnowledgeBaseData]:
        del admin
        try:
            item = _service(request).get_knowledge_base(knowledge_base_id)
            data = _kb_data(item)
        finally:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    def _chunk_config_data(item: ChunkConfigView) -> ChunkConfigData:
        return ChunkConfigData(
            chunk_config=item.chunk_config,
            chunk_config_hash=item.chunk_config_hash,
            exact_chunk_sizes=_exact_chunk_sizes(item.chunk_config),
            updated_by=item.updated_by,
            updated_at=item.updated_at,
        )

    def _index_version_data(item: IndexVersionSummary) -> IndexVersionData:
        return IndexVersionData(
            id=item.id,
            knowledge_base_id=item.knowledge_base_id,
            embedding_version=item.embedding_version,
            model_key=item.model_key,
            chunk_config_hash=item.chunk_config_hash,
            status=item.status,
            created_at=item.created_at,
        )

    @router.get(
        "/knowledge-bases/{knowledge_base_id}/chunk-config",
        response_model=ResponseResult[ChunkConfigData],
        summary="Get knowledge-base default chunk config",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | _openapi_example_response(
                "synthetic",
                "Synthetic KB default chunk config",
                {
                    "code": 10000,
                    "msg": "success",
                    "trace_id": _SYNTHETIC_TRACE_ID,
                    "data": {
                        "chunk_config": {
                            "target_tokens": 512,
                            "overlap_tokens": 64,
                            "min_tokens": 64,
                            "max_tokens": 1024,
                            "strategy": "structure",
                        },
                        "chunk_config_hash": "cfg_hash_example_01",
                        "updated_by": "admin_example_01",
                        "updated_at": "2026-11-05T00:00:00Z",
                    },
                },
            )
        ),
    )
    def get_chunk_config(
        knowledge_base_id: Annotated[str, _KB_PATH],
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ChunkConfigData]:
        del admin
        try:
            item = _service(request).get_chunk_config(knowledge_base_id)
            data = _chunk_config_data(item)
        finally:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.put(
        "/knowledge-bases/{knowledge_base_id}/chunk-config",
        response_model=ResponseResult[ChunkConfigData],
        summary="Update knowledge-base default chunk config",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | _openapi_example_response(
                "synthetic",
                "Synthetic updated KB default chunk config",
                {
                    "code": 10000,
                    "msg": "success",
                    "trace_id": _SYNTHETIC_TRACE_ID,
                    "data": {
                        "chunk_config": {
                            "target_tokens": 384,
                            "overlap_tokens": 48,
                            "min_tokens": 48,
                            "max_tokens": 768,
                            "strategy": "structure",
                        },
                        "chunk_config_hash": "cfg_hash_example_02",
                        "updated_by": "admin_example_01",
                        "updated_at": "2026-11-05T01:00:00Z",
                    },
                },
            )
        ),
    )
    def put_chunk_config(
        knowledge_base_id: Annotated[str, _KB_PATH],
        body: UpdateChunkConfigRequest,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ChunkConfigData]:
        try:
            started = time.perf_counter()
            config = ChunkConfig(
                target_tokens=body.target_tokens,
                overlap_tokens=body.overlap_tokens,
                min_tokens=body.min_tokens,
                max_tokens=body.max_tokens,
                strategy="structure",  # type: ignore[arg-type]
            )
            if body.strategy != "structure":
                raise ValueError("only strategy='structure' is supported")
            item = _service(request).update_chunk_config(
                knowledge_base_id,
                config=config,
                updated_by=admin.id,
            )
            _audit(
                request,
                admin,
                action="update_chunk_config",
                resource_type="knowledge_base",
                resource_id=knowledge_base_id,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
            data = _chunk_config_data(item)
            _close(request, commit=True)
        except ValueError as exc:
            _close(request, commit=False)
            raise RequestValidationError(
                [{"loc": ["body"], "msg": str(exc), "type": "value_error"}]
            ) from exc
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.get(
        "/knowledge-bases/{knowledge_base_id}/index-versions",
        response_model=ResponseResult[IndexVersionListData],
        summary="List index versions for a knowledge base",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | _openapi_example_response(
                "synthetic",
                "Synthetic index-version page",
                {
                    "code": 10000,
                    "msg": "success",
                    "trace_id": _SYNTHETIC_TRACE_ID,
                    "data": {
                        "total": 1,
                        "offset": 0,
                        "limit": 50,
                        "items": [
                            {
                                "id": _SYNTHETIC_INDEX_ID,
                                "knowledge_base_id": _SYNTHETIC_KB_ID,
                                "embedding_version": "emb_v1_example",
                                "model_key": "text-embedding-example",
                                "chunk_config_hash": "cfg_hash_example_01",
                                "status": "active",
                                "created_at": "2026-11-05T00:00:00Z",
                            }
                        ],
                    },
                },
            )
        ),
    )
    def list_index_versions(
        knowledge_base_id: Annotated[str, _KB_PATH],
        request: Request,
        status: str | None = _INDEX_STATUS_QUERY,
        offset: int = _OFFSET_QUERY,
        limit: int = _LIMIT_QUERY,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[IndexVersionListData]:
        del admin
        try:
            page = _service(request).list_index_versions(
                knowledge_base_id,
                status=status,
                offset=offset,
                limit=limit,
            )
            data = IndexVersionListData(
                total=page.total,
                offset=page.offset,
                limit=page.limit,
                items=[_index_version_data(item) for item in page.items],
            )
        except ValueError as exc:
            _close(request, commit=False)
            raise RequestValidationError(
                [{"loc": ["query"], "msg": str(exc), "type": "value_error"}]
            ) from exc
        except Exception:
            _close(request, commit=False)
            raise
        else:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.post(
        "/knowledge-bases/{knowledge_base_id}/deactivate",
        response_model=ResponseResult[KnowledgeBaseData],
        summary="Deactivate a knowledge base",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
        ),
    )
    def deactivate_knowledge_base(
        knowledge_base_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[KnowledgeBaseData]:
        try:
            started = time.perf_counter()
            item = _service(request).deactivate_knowledge_base(knowledge_base_id)
            _audit(
                request,
                admin,
                action="deactivate",
                resource_type="knowledge_base",
                resource_id=item.id,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
            data = _kb_data(item)
            _close(request, commit=True)
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.get(
        "/knowledge-bases/{knowledge_base_id}/documents",
        response_model=ResponseResult[DocumentListData],
        summary="List documents in a knowledge base",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | _openapi_example_response(
                "synthetic",
                "Synthetic document page",
                {
                    "code": 10000,
                    "msg": "success",
                    "trace_id": _SYNTHETIC_TRACE_ID,
                    "data": {
                        "total": 1,
                        "offset": 0,
                        "limit": 50,
                        "items": [
                            {
                                "id": _SYNTHETIC_DOC_ID,
                                "knowledge_base_id": _SYNTHETIC_KB_ID,
                                "title": "Employee Handbook",
                                "source_type": "local",
                                "external_id": "handbook.md",
                                "source_url": "https://example.test/handbook.md",
                                "active_revision_id": "rev_example_01",
                                "active_revision_status": "active",
                                "updated_at": "2026-11-05T00:00:00Z",
                            }
                        ],
                    },
                },
            )
        ),
    )
    def list_documents(
        knowledge_base_id: Annotated[str, _KB_PATH],
        request: Request,
        query: str | None = _DOC_QUERY_QUERY,
        status: str | None = _DOC_STATUS_QUERY,
        include_soft_deleted: bool = _INCLUDE_SOFT_DELETED_QUERY,
        offset: int = _OFFSET_QUERY,
        limit: int = _LIMIT_QUERY,
        tag: Annotated[
            DocumentTag | None, Query(description="Exact, normalized document tag.")
        ] = None,
        published_only: Annotated[
            bool, Query(description="Limit to documents published in the active index.")
        ] = False,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[DocumentListData]:
        del admin
        try:
            page = _service(request).list_documents(
                knowledge_base_id,
                query=query,
                status=status,
                include_soft_deleted=include_soft_deleted,
                tag=tag,
                published_only=published_only,
                offset=offset,
                limit=limit,
            )
            data = DocumentListData(
                total=page.total,
                offset=page.offset,
                limit=page.limit,
                requested_tag=request.query_params.get("tag")
                if tag is not None
                else None,
                applied_tag=tag,
                items=[_doc_data(item) for item in page.items],
            )
        except ValueError as exc:
            _close(request, commit=False)
            raise RequestValidationError(
                [{"loc": ["query"], "msg": str(exc), "type": "value_error"}]
            ) from exc
        except Exception:
            _close(request, commit=False)
            raise
        else:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.put(
        "/documents/{document_id}/tags",
        response_model=ResponseResult[DocumentData],
        summary="Replace document tags using the last observed tags",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | {
                409: {
                    "model": ResponseResult[DocumentTagConflictData],
                    "description": "Document or tags changed since the last read",
                },
            }
        ),
    )
    def update_document_tags(
        document_id: Annotated[str, Path(min_length=1, max_length=128)],
        body: UpdateDocumentTagsRequest,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[DocumentData]:
        try:
            item = _service(request).update_document_tags(
                document_id, tags=body.tags, expected_tags=body.expected_tags
            )
            _audit(
                request,
                admin,
                action="update_tags",
                resource_type="document",
                resource_id=item.id,
            )
            data = _doc_data(item)
            _close(request, commit=True)
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.get(
        "/documents/{document_id}",
        response_model=ResponseResult[DocumentDetailData],
        summary="Get document detail with revisions",
        responses=ADMIN_UNAUTHORIZED_RESPONSE | ADMIN_NOT_FOUND_RESPONSE,
    )
    def get_document(
        document_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[DocumentDetailData]:
        del admin
        try:
            detail = _service(request).get_document(document_id)
            data = DocumentDetailData(
                document=_doc_data(detail.document),
                revisions=[
                    RevisionData(
                        id=rev.id,
                        status=rev.status,
                        content_hash=rev.content_hash,
                        chunk_count=rev.chunk_count,
                        created_at=rev.created_at,
                        chunk_config_hash=rev.chunk_config_hash,
                        chunk_config_json=rev.chunk_config_json,
                        exact_chunk_sizes=(
                            _exact_chunk_sizes(rev.chunk_config_json)
                            if rev.config_replayable
                            else None
                        ),
                        config_replayable=rev.config_replayable,
                        reparse_id=rev.reparse_id,
                        has_searchable_pdf=rev.has_searchable_pdf,
                    )
                    for rev in detail.revisions
                ],
                active_index_version_id=detail.active_index_version_id,
                active_index_status=detail.active_index_status,
                reparse_status=detail.reparse_status,
            )
        finally:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.get(
        "/documents/{document_id}/searchable-pdf",
        response_class=Response,
        summary="Download the searchable PDF for a document revision",
        responses=_PDF_DOWNLOAD_RESPONSES,
    )
    def download_revision_pdf(
        document_id: Annotated[str, Path(min_length=1, max_length=128)],
        revision_id: Annotated[str, Query(min_length=1, max_length=128)],
        request: Request,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> Response:
        try:
            return _pdf_attachment(
                _service(request).get_searchable_pdf(document_id, revision_id)
            )
        finally:
            _close(request, commit=False)

    @router.post(
        "/documents/{document_id}/reparse",
        response_model=ResponseResult[ReparsedDocumentData],
        summary="Stage a text document revision with the current chunk config",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | ADMIN_CONFLICT_RESPONSE
        ),
    )
    def reparse_document(
        document_id: str,
        payload: ReparseDocumentRequest,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ReparsedDocumentData]:
        try:
            item = _service(request).reparse_document(
                document_id,
                expected_active_revision_id=payload.expected_active_revision_id,
                expected_chunk_config_hash=payload.expected_chunk_config_hash,
            )
            _audit(
                request,
                admin,
                action="reparse",
                resource_type="document",
                resource_id=item.document_id,
            )
            data = ReparsedDocumentData(
                document_id=item.document_id,
                revision_id=item.revision_id,
                chunk_count=item.chunk_count,
                status=item.status,
                reparse_id=item.reparse_id,
            )
            _close(request, commit=True)
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.post(
        "/documents/{document_id}/reparse/{reparse_id}/withdraw",
        response_model=ResponseResult[WithdrawnReparseData],
        summary="Withdraw a staged text document revision",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | ADMIN_CONFLICT_RESPONSE
        ),
    )
    def withdraw_reparse(
        document_id: str,
        reparse_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[WithdrawnReparseData]:
        try:
            revision_id = _service(request).withdraw_reparse(document_id, reparse_id)
            _audit(
                request,
                admin,
                action="withdraw_reparse",
                resource_type="document",
                resource_id=document_id,
            )
            _close(request, commit=True)
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000,
            msg="success",
            trace_id=_ensure_trace_id(request),
            data=WithdrawnReparseData(revision_id=revision_id, status="inactive"),
        )

    @router.post(
        "/documents/{document_id}/deactivate",
        response_model=ResponseResult[DocumentData],
        summary="Deactivate a document (exclude from retrieval)",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | ADMIN_CONFLICT_RESPONSE
        ),
    )
    def deactivate_document(
        document_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[DocumentData]:
        try:
            started = time.perf_counter()
            item = _service(request).deactivate_document(document_id)
            _audit(
                request,
                admin,
                action="deactivate",
                resource_type="document",
                resource_id=item.id,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
            data = _doc_data(item)
            _close(request, commit=True)
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.delete(
        "/documents/{document_id}",
        response_model=ResponseResult[DocumentData],
        summary="Soft-delete a document (mark revisions purged)",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_CONFLICT_RESPONSE
        ),
    )
    def soft_delete_document(
        document_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[DocumentData]:
        try:
            started = time.perf_counter()
            item = _service(request).soft_delete_document(document_id)
            _audit(
                request,
                admin,
                action="soft_delete",
                resource_type="document",
                resource_id=item.id,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
            data = _doc_data(item)
            _close(request, commit=True)
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.post(
        "/knowledge-bases/{knowledge_base_id}/reindex",
        response_model=ResponseResult[JobData],
        status_code=202,
        summary="Enqueue a knowledge-base reindex job",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | ADMIN_CONFLICT_RESPONSE
        ),
    )
    def reindex_knowledge_base(
        knowledge_base_id: str,
        request: Request,
        payload: ReindexKnowledgeBaseRequest | None = None,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> JSONResponse:
        try:
            started = time.perf_counter()
            trace_id = _ensure_trace_id(request)
            job = JobService(request.state.db_session).enqueue_reindex_knowledge_base(
                knowledge_base_id,
                trace_id=trace_id,
                created_by_admin_id=admin.id,
                reparse_id=payload.reparse_id if payload else None,
            )
            _audit(
                request,
                admin,
                action="reindex",
                resource_type="knowledge_base",
                resource_id=knowledge_base_id,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
            _close(request, commit=True)
        except Exception:
            _close(request, commit=False)
            raise
        submit_job(job.id)
        envelope = ResponseResult(
            code=10000,
            msg="accepted",
            trace_id=trace_id,
            data=_job_data(job),
        )
        return JSONResponse(
            status_code=202,
            content=envelope.model_dump(mode="json"),
        )

    def _submit_document_index_job(
        document_id: str,
        request: Request,
        admin: Admin,
        *,
        single_document: bool,
        expected_revision_id: str | None = None,
    ) -> JSONResponse:
        try:
            started = time.perf_counter()
            trace_id = _ensure_trace_id(request)
            service = JobService(request.state.db_session)
            job = (
                service.enqueue_publish_document_index(
                    document_id,
                    expected_revision_id=expected_revision_id,
                    trace_id=trace_id,
                    created_by_admin_id=admin.id,
                )
                if single_document
                else service.enqueue_reindex_document(
                    document_id,
                    trace_id=trace_id,
                    created_by_admin_id=admin.id,
                )
            )
            _audit(
                request,
                admin,
                action="publish_index" if single_document else "reindex",
                resource_type="document",
                resource_id=document_id,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
            _close(request, commit=True)
        except Exception:
            _close(request, commit=False)
            raise
        submit_job(job.id)
        envelope = ResponseResult(
            code=10000,
            msg="accepted",
            trace_id=trace_id,
            data=_job_data(job),
        )
        return JSONResponse(
            status_code=202,
            content=envelope.model_dump(mode="json"),
        )

    @router.post(
        "/documents/{document_id}/reindex",
        response_model=ResponseResult[JobData],
        status_code=202,
        summary="Enqueue a document reindex job (rebuilds its knowledge base)",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | ADMIN_CONFLICT_RESPONSE
        ),
    )
    def reindex_document(
        document_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> JSONResponse:
        return _submit_document_index_job(
            document_id, request, admin, single_document=False
        )

    @router.post(
        "/documents/{document_id}/publish-index",
        response_model=ResponseResult[JobData],
        status_code=202,
        summary="Enqueue indexing for one document, retaining other published vectors",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | ADMIN_CONFLICT_RESPONSE
        ),
    )
    def publish_document_index(
        document_id: str,
        request: Request,
        payload: PublishDocumentIndexRequest | None = None,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> JSONResponse:
        return _submit_document_index_job(
            document_id,
            request,
            admin,
            single_document=True,
            expected_revision_id=payload.revision_id if payload is not None else None,
        )

    @router.post(
        "/knowledge-bases/{knowledge_base_id}/documents/publish-index",
        response_model=ResponseResult[DocumentIndexSubmissionsData],
        status_code=202,
        summary="Queue indexing for selected document revisions in one knowledge base",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | ADMIN_CONFLICT_RESPONSE
        ),
    )
    def publish_document_indexes(
        knowledge_base_id: Annotated[str, _BATCH_KB_PATH],
        request: Request,
        payload: PublishDocumentIndexesRequest,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[DocumentIndexSubmissionsData]:
        trace_id = _ensure_trace_id(request)
        admin_id = admin.id
        targets = [
            (target.document_id, target.revision_id) for target in payload.targets
        ]
        try:
            started = time.perf_counter()
            results = JobService(
                request.state.db_session
            ).enqueue_publish_document_indexes(
                knowledge_base_id,
                targets,
                trace_id=trace_id,
                created_by_admin_id=admin_id,
            )
            _close(request, commit=True)
        except Exception as exc:
            _close(request, commit=False)
            logger.info(
                "admin_batch_index_submission_rejected",
                extra={
                    "admin_id": admin_id,
                    "knowledge_base_id": knowledge_base_id,
                    "trace_id": trace_id,
                    "error_type": type(exc).__name__,
                },
            )
            raise
        accepted_ids = [item.job_id for item in results if item.job_id is not None]
        _audit(
            request,
            admin,
            action="publish_document_indexes",
            resource_type="knowledge_base",
            resource_id=knowledge_base_id,
            latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            outcome={
                "result": "accepted",
                "job_ids": accepted_ids,
                "rejected_count": len(targets) - len(accepted_ids),
            },
        )
        items: list[DocumentIndexSubmissionData] = []
        for (document_id, revision_id), result in zip(targets, results, strict=True):
            if result.job_id is not None:
                submit_job(result.job_id)
            items.append(
                DocumentIndexSubmissionData(
                    document_id=document_id,
                    revision_id=revision_id,
                    job_id=result.job_id,
                    error=result.error,
                )
            )
        return ResponseResult(
            code=10000,
            msg="accepted",
            trace_id=trace_id,
            data=DocumentIndexSubmissionsData(items=items),
        )

    @router.get(
        "/knowledge-bases/{knowledge_base_id}/document-index-jobs",
        response_model=ResponseResult[DocumentIndexJobsData],
        summary="Read selected document indexing jobs in one knowledge base",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
        ),
    )
    def read_document_index_jobs(
        knowledge_base_id: Annotated[str, _BATCH_KB_PATH],
        request: Request,
        job_id: Annotated[
            list[BatchIdentifier],
            Query(min_length=1, max_length=_MAX_DOCUMENT_INDEX_BATCH),
        ],
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[DocumentIndexJobsData]:
        try:
            jobs = JobService(request.state.db_session).list_document_index_jobs(
                knowledge_base_id, job_id
            )
        finally:
            _close(request, commit=False)
        return ResponseResult(
            code=10000,
            msg="success",
            trace_id=_ensure_trace_id(request),
            data=DocumentIndexJobsData(
                items=[
                    DocumentIndexJobData(job=_job_data(job), title=title)
                    for job, title in jobs
                ]
            ),
        )

    @router.get(
        "/jobs",
        response_model=ResponseResult[JobListData],
        summary="List control-plane jobs",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | _openapi_example_response(
                "synthetic",
                "Synthetic job page",
                {
                    "code": 10000,
                    "msg": "success",
                    "trace_id": _SYNTHETIC_TRACE_ID,
                    "data": {
                        "total": 1,
                        "offset": 0,
                        "limit": 50,
                        "items": [
                            {
                                "id": _SYNTHETIC_JOB_ID,
                                "kind": "sync_knowledge_base",
                                "status": "failed",
                                "knowledge_base_id": _SYNTHETIC_KB_ID,
                                "document_id": None,
                                "error_message": "synthetic failure for docs",
                                "created_at": "2026-11-05T00:00:00Z",
                                "started_at": "2026-11-05T00:00:01Z",
                                "finished_at": "2026-11-05T00:00:02Z",
                                "attempt": 1,
                                "max_attempts": 3,
                                "cancel_requested_at": None,
                            }
                        ],
                    },
                },
            )
        ),
    )
    def list_jobs(
        request: Request,
        knowledge_base_id: str | None = _JOB_KB_QUERY,
        kind: str | None = _JOB_KIND_QUERY,
        status: str | None = _JOB_STATUS_QUERY,
        offset: int = _OFFSET_QUERY,
        limit: int = _LIMIT_QUERY,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[JobListData]:
        del admin
        try:
            page = JobService(request.state.db_session).list(
                knowledge_base_id=knowledge_base_id,
                kind=kind,
                status=status,
                offset=offset,
                limit=limit,
            )
            data = JobListData(
                total=page.total,
                offset=page.offset,
                limit=page.limit,
                items=[_job_data(item) for item in page.items],
            )
        except ValueError as exc:
            _close(request, commit=False)
            raise RequestValidationError(
                [{"loc": ["query"], "msg": str(exc), "type": "value_error"}]
            ) from exc
        except Exception:
            _close(request, commit=False)
            raise
        else:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.get(
        "/jobs/{job_id}",
        response_model=ResponseResult[JobData],
        summary="Get a job by id",
        responses=ADMIN_UNAUTHORIZED_RESPONSE | ADMIN_NOT_FOUND_RESPONSE,
    )
    def get_job(
        job_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[JobData]:
        del admin
        try:
            job = JobService(request.state.db_session).get(job_id)
            data = _job_data(job)
        finally:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.post(
        "/jobs/{job_id}/cancel",
        response_model=ResponseResult[JobData],
        summary="Cancel a pending job or request cancel for a running job",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | ADMIN_CONFLICT_RESPONSE
        ),
    )
    def cancel_job(
        job_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[JobData]:
        try:
            started = time.perf_counter()
            job = JobService(request.state.db_session).cancel(job_id, admin_id=admin.id)
            _audit(
                request,
                admin,
                action="cancel",
                resource_type="job",
                resource_id=job_id,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
            data = _job_data(job)
            _close(request, commit=True)
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    def _binding_data(item: SourceBindingRecord) -> SourceBindingData:
        return SourceBindingData(
            id=item.id,
            knowledge_base_id=item.knowledge_base_id,
            source_type=item.source_type,
            source_space_id=item.source_space_id,
            source_root_id=item.source_root_id,
            enabled=item.enabled,
            created_at=item.created_at,
            updated_at=item.updated_at,
        )

    def _chunk_data(item: ChunkSummary) -> ChunkData:
        return ChunkData(
            id=item.id,
            revision_id=item.revision_id,
            position=item.position,
            content=item.text,
            token_count=item.token_count,
            metadata=item.metadata,
        )

    @router.get(
        "/knowledge-bases/{knowledge_base_id}/documents/{document_id}/chunks/{chunk_id}",
        response_model=ResponseResult[CitationLocationData],
        summary="Locate a cited chunk in its document revision",
        responses=(
            _IMPORT_READ_ERRORS
            | _IMPORT_ACCESS_ERRORS
            | _IMPORT_CONFLICT
            | ADMIN_VALIDATION_RESPONSE
        ),
    )
    def get_citation_location(
        knowledge_base_id: Annotated[str, _KB_PATH],
        document_id: Annotated[str, Path(min_length=1, max_length=128)],
        chunk_id: Annotated[str, Path(min_length=1, max_length=128)],
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[CitationLocationData]:
        del admin
        try:
            location = _service(request).get_citation_location(
                knowledge_base_id, document_id, chunk_id
            )
            data = CitationLocationData(
                knowledge_base_id=location.knowledge_base_id,
                document_id=location.document_id,
                revision_id=location.revision_id,
                chunk_id=location.chunk_id,
                position=location.position,
            )
        finally:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.get(
        "/revisions/{revision_id}/chunks",
        response_model=ResponseResult[RevisionChunksData],
        summary="List chunks for a document revision",
        responses=_IMPORT_READ_ERRORS | _IMPORT_ACCESS_ERRORS | _IMPORT_CONFLICT,
    )
    def list_revision_chunks(
        revision_id: str,
        request: Request,
        offset: int = 0,
        limit: int = 50,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[RevisionChunksData]:
        del admin
        try:
            page = _service(request).list_revision_chunks(
                revision_id, offset=offset, limit=limit
            )
            data = RevisionChunksData(
                revision_id=page.revision_id,
                total=page.total,
                offset=page.offset,
                limit=page.limit,
                items=[_chunk_data(item) for item in page.items],
            )
        except ValueError as exc:
            _close(request, commit=False)
            raise RequestValidationError(
                [{"loc": ["query"], "msg": str(exc), "type": "value_error"}]
            ) from exc
        except Exception:
            _close(request, commit=False)
            raise
        else:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.get(
        "/knowledge-bases/{knowledge_base_id}/source-bindings",
        response_model=ResponseResult[list[SourceBindingData]],
        summary="List knowledge source bindings",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
        ),
    )
    def list_source_bindings(
        knowledge_base_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[list[SourceBindingData]]:
        del admin
        try:
            items = _service(request).list_source_bindings(knowledge_base_id)
            data = [_binding_data(item) for item in items]
        finally:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.put(
        "/knowledge-bases/{knowledge_base_id}/source-bindings",
        response_model=ResponseResult[list[SourceBindingData]],
        summary="Replace knowledge source bindings",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
        ),
    )
    def replace_source_bindings(
        knowledge_base_id: str,
        body: ReplaceSourceBindingsRequest,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[list[SourceBindingData]]:
        try:
            started = time.perf_counter()
            tuples = [
                (
                    item.source_type,
                    item.source_space_id,
                    item.source_root_id,
                    item.enabled,
                )
                for item in body.bindings
            ]
            items = _service(request).replace_source_bindings(knowledge_base_id, tuples)
            _audit(
                request,
                admin,
                action="replace_source_bindings",
                resource_type="knowledge_base",
                resource_id=knowledge_base_id,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
            data = [_binding_data(item) for item in items]
            _close(request, commit=True)
        except ValueError as exc:
            _close(request, commit=False)
            raise RequestValidationError(
                [{"loc": ["body", "bindings"], "msg": str(exc), "type": "value_error"}]
            ) from exc
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    def _sync_run_data(item: SyncRunRecord) -> SyncRunData:
        return SyncRunData(
            id=item.id,
            knowledge_base_id=item.knowledge_base_id,
            binding_id=item.binding_id,
            job_id=item.job_id,
            status=item.status,
            cursor=item.cursor,
            started_at=item.started_at,
            finished_at=item.finished_at,
            success_count=item.success_count,
            skip_count=item.skip_count,
            fail_count=item.fail_count,
            error_message=item.error_message,
        )

    @router.post(
        "/knowledge-bases/{knowledge_base_id}/sync",
        response_model=ResponseResult[JobData],
        status_code=202,
        summary="Enqueue a knowledge-base sync job for enabled bindings",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | ADMIN_CONFLICT_RESPONSE
        ),
    )
    def sync_knowledge_base(
        knowledge_base_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> JSONResponse:
        try:
            started = time.perf_counter()
            trace_id = _ensure_trace_id(request)
            job = JobService(request.state.db_session).enqueue_sync_knowledge_base(
                knowledge_base_id,
                trace_id=trace_id,
                created_by_admin_id=admin.id,
            )
            _audit(
                request,
                admin,
                action="sync",
                resource_type="knowledge_base",
                resource_id=knowledge_base_id,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
            _close(request, commit=True)
        except Exception:
            _close(request, commit=False)
            raise
        submit_job(job.id)
        envelope = ResponseResult(
            code=10000,
            msg="accepted",
            trace_id=trace_id,
            data=_job_data(job),
        )
        return JSONResponse(
            status_code=202,
            content=envelope.model_dump(mode="json"),
        )

    @router.get(
        "/knowledge-bases/{knowledge_base_id}/sync-runs",
        response_model=ResponseResult[list[SyncRunData]],
        summary="List sync runs for a knowledge base",
        responses=ADMIN_UNAUTHORIZED_RESPONSE | ADMIN_NOT_FOUND_RESPONSE,
    )
    def list_sync_runs(
        knowledge_base_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[list[SyncRunData]]:
        del admin
        try:
            items = SyncService(
                request.state.db_session, request.app.state.settings
            ).list_runs(knowledge_base_id)
            data = [_sync_run_data(item) for item in items]
        finally:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.get(
        "/sync-runs/{sync_run_id}",
        response_model=ResponseResult[SyncRunData],
        summary="Get a sync run by id",
        responses=ADMIN_UNAUTHORIZED_RESPONSE | ADMIN_NOT_FOUND_RESPONSE,
    )
    def get_sync_run(
        sync_run_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[SyncRunData]:
        del admin
        try:
            item = SyncService(
                request.state.db_session, request.app.state.settings
            ).get_run(sync_run_id)
            data = _sync_run_data(item)
        finally:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.get(
        "/ops/status",
        response_model=ResponseResult[OpsStatusData],
        summary="Read-only ops status for workers, jobs, and sync runs",
        responses=ADMIN_UNAUTHORIZED_RESPONSE,
    )
    def ops_status(
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[OpsStatusData]:
        del admin
        settings = request.app.state.settings
        now = datetime.now(UTC)
        try:
            session: Session = request.state.db_session
            session.execute(select(1))
            activity = active_workers(
                session, now=now, stale_seconds=settings.worker_heartbeat_stale_seconds
            )
            workers = [
                OpsWorkerData.model_validate(worker, from_attributes=True)
                for worker in activity
            ]
            queues = queue_health(
                session,
                activity,
                now=now,
                settings=settings,
            )
            job_rows = session.execute(
                select(Job, Admin.username)
                .outerjoin(Admin, Admin.id == Job.created_by_admin_id)
                .order_by(desc(Job.created_at))
                .limit(20)
            ).all()
            recent_jobs = [
                OpsJobSummary(
                    id=job.id,
                    kind=job.kind,
                    status=job.status,
                    knowledge_base_id=job.knowledge_base_id,
                    created_by_username=created_by_username,
                    attempt=job.attempt,
                    error_message=job.error_message,
                    created_at=job.created_at,
                    finished_at=job.finished_at,
                )
                for job, created_by_username in job_rows
            ]
            sync_rows = session.scalars(
                select(SyncRun).order_by(desc(SyncRun.started_at)).limit(20)
            ).all()
            recent_sync = [
                OpsSyncRunSummary(
                    id=row.id,
                    knowledge_base_id=row.knowledge_base_id,
                    binding_id=row.binding_id,
                    status=row.status,
                    success_count=row.success_count,
                    fail_count=row.fail_count,
                    started_at=row.started_at,
                    finished_at=row.finished_at,
                    error_message=row.error_message,
                )
                for row in sync_rows
            ]
            ready_result = check_readiness(
                request.app.state.session_factory,
                settings=settings,
                use_cache=False,
            )
            data = OpsStatusData(
                db_ok=True,
                ready=OpsReadySummary(
                    status=ready_result.status,
                    code=ready_result.code,
                    msg=ready_result.msg,
                    http_status=ready_result.http_status,
                ),
                workers=workers,
                queues=queues,
                recent_jobs=recent_jobs,
                recent_sync_runs=recent_sync,
                generated_at=now,
            )
        finally:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    def _preview_data(item: PreviewView) -> PreviewData:
        return PreviewData(
            preview_id=item.preview_id,
            expires_at=item.expires_at,
            knowledge_base_id=item.knowledge_base_id,
            filename=item.filename,
            title=item.title,
            size_bytes=item.size_bytes,
            content_hash=item.content_hash,
            chunk_config=item.chunk_config,
            chunk_config_hash=item.chunk_config_hash,
            chunk_count=item.chunk_count,
            token_count=item.token_count,
            warnings=list(item.warnings),
            chunks=[
                PreviewChunkData(
                    position=chunk.position,
                    content=chunk.content,
                    token_count=chunk.token_count,
                    heading_path=list(chunk.heading_path),
                    structure_type=chunk.structure_type,
                )
                for chunk in item.chunks
            ],
        )

    def _uploaded_document_data(item: UploadedDocumentView) -> UploadedDocumentData:
        return UploadedDocumentData(
            document_id=item.document_id,
            revision_id=item.revision_id,
            knowledge_base_id=item.knowledge_base_id,
            source_type=item.source_type,
            external_id=item.external_id,
            title=item.title,
            source_url=item.source_url,
            content_hash=item.content_hash,
            chunk_config_hash=item.chunk_config_hash,
            chunk_count=item.chunk_count,
            status=item.status,
        )

    def _chunk_config_from_form(
        *,
        target_tokens: int | None,
        overlap_tokens: int | None,
        min_tokens: int | None,
        max_tokens: int | None,
        strategy: str | None,
        fallback: ChunkConfig,
    ) -> ChunkConfig:
        resolved_target = (
            target_tokens if target_tokens is not None else fallback.target_tokens
        )
        resolved_overlap = (
            overlap_tokens if overlap_tokens is not None else fallback.overlap_tokens
        )
        resolved_min = min_tokens if min_tokens is not None else fallback.min_tokens
        resolved_max = max_tokens if max_tokens is not None else fallback.max_tokens
        return ChunkConfig(
            target_tokens=resolved_target,
            overlap_tokens=resolved_overlap,
            min_tokens=resolved_min,
            max_tokens=resolved_max,
            strategy=(strategy or fallback.strategy),  # type: ignore[arg-type]
        )

    def _imports(request: Request) -> DocumentImportService:
        return DocumentImportService(
            request.state.db_session, request.app.state.settings
        )

    @router.get(
        "/document-imports/capabilities",
        response_model=ResponseResult[ImportCapabilitiesData],
        summary="Read enabled document import formats",
        responses=_IMPORT_READ_ERRORS,
    )
    def get_document_import_capabilities(
        request: Request,
        knowledge_base_id: str = Query(min_length=1, max_length=128),  # noqa: B008
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ImportCapabilitiesData]:
        service = _imports(request)
        try:
            kb = service.require_knowledge_base(knowledge_base_id)
            enabled = (
                service.settings.document_imports_enabled and kb.status == "active"
            )
            scope = (
                approved_binding(service.session, service.settings, kb.id)
                if enabled and cloud_workers_ready(service.session, service.settings)
                else None
            )
            return ResponseResult(
                code=10000,
                msg="success",
                trace_id=_ensure_trace_id(request),
                data=ImportCapabilitiesData(
                    file_formats=list(SIGNATURES) if enabled else [],
                    max_file_bytes=service.settings.preview_max_bytes,
                    pdf_ocr_enabled=enabled and service.settings.pdf_ocr_enabled,
                    link_bindings=(
                        ImportLinkBindingData(
                            binding_id=scope.id, link_types=scope.approval.link_types
                        ),
                    )
                    if scope
                    else (),
                ),
            )
        finally:
            _close(request, commit=False)

    async def _accept_file_import(
        request: Request,
        admin: Admin,
        *,
        knowledge_base_id: str,
        request_key: str,
        file: UploadFile,
        title: str | None = None,
        replacement: ReplacementTarget | None = None,
    ) -> ResponseResult[ImportAcceptedData]:
        try:
            service = _imports(request)
            if replacement is None and not service.settings.document_imports_enabled:
                raise DocumentImportError("import_disabled", 503)
            try:
                content = await read_upload_capped(
                    file, max_bytes=service.settings.preview_max_bytes
                )
            except RequestValidationError as exc:
                raise DocumentImportError("file_too_large", 413) from exc
            row = service.create_file(
                admin_id=admin.id,
                knowledge_base_id=knowledge_base_id,
                request_key=request_key,
                filename=file.filename or "",
                title=title,
                content=content,
                trace_id=_ensure_trace_id(request),
                replacement=replacement,
            )
            data = ImportAcceptedData(import_id=row.id, job_id=row.job_id)
            _audit(
                request,
                admin,
                action=(
                    "create_document_replacement"
                    if replacement
                    else "create_document_import"
                ),
                resource_type="document_import",
                resource_id=row.id,
            )
            _close(request, commit=True)
        except ValueError as exc:
            _close(request, commit=False)
            raise RequestValidationError(
                [{"loc": ["body", "file"], "msg": str(exc), "type": "value_error"}]
            ) from exc
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.post(
        "/knowledge-bases/{knowledge_base_id}/documents/{document_id}/replacement-imports",
        response_model=ResponseResult[ImportAcceptedData],
        status_code=202,
        summary="Queue a local file as a replacement for this document",
        responses=_IMPORT_CREATE_ERRORS,
    )
    async def create_document_replacement(
        request: Request,
        knowledge_base_id: str,
        document_id: str,
        expected_active_revision_id: str = Form(
            min_length=1, max_length=128, pattern=r"^[^\x00]+$"
        ),  # noqa: B008
        expected_ready_revision_id: str | None = Form(
            default=None, min_length=1, max_length=128, pattern=r"^[^\x00]+$"
        ),  # noqa: B008
        request_key: str = Form(  # noqa: B008
            min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"
        ),
        file: UploadFile = File(...),  # noqa: B008
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ImportAcceptedData]:
        for path_id in (knowledge_base_id, document_id):
            if not path_id or len(path_id) > 128 or "\x00" in path_id:
                raise ResourceNotFoundError("document not found")
        return await _accept_file_import(
            request,
            admin,
            knowledge_base_id=knowledge_base_id,
            request_key=request_key,
            file=file,
            replacement=ReplacementTarget(
                document_id=document_id,
                active_revision_id=expected_active_revision_id,
                ready_revision_id=expected_ready_revision_id,
            ),
        )

    @router.get(
        "/knowledge-bases/{knowledge_base_id}/documents/{document_id}/replacement-imports",
        response_model=ResponseResult[ImportAcceptedData],
        summary="Find an accepted replacement request without queueing a job",
        responses=_IMPORT_READ_ERRORS,
    )
    def find_document_replacement(
        request: Request,
        knowledge_base_id: str,
        document_id: str,
        request_key: str = Query(  # noqa: B008
            min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"
        ),
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ImportAcceptedData]:
        try:
            import_id, job_id = _imports(request).find_owned_replacement(
                admin.id, knowledge_base_id, document_id, request_key
            )
        finally:
            _close(request, commit=False)
        return ResponseResult(
            code=10000,
            msg="success",
            trace_id=_ensure_trace_id(request),
            data=ImportAcceptedData(import_id=import_id, job_id=job_id),
        )

    @router.post(
        "/document-imports/file",
        response_model=ResponseResult[ImportAcceptedData],
        status_code=202,
        summary="Queue a binary file for document preview",
        responses=_IMPORT_CREATE_ERRORS,
    )
    async def create_file_import(
        request: Request,
        knowledge_base_id: str = Form(min_length=1, max_length=128),  # noqa: B008
        request_key: str = Form(  # noqa: B008
            min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"
        ),
        file: UploadFile = File(...),  # noqa: B008
        title: str | None = Form(default=None, max_length=512),  # noqa: B008
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ImportAcceptedData]:
        return await _accept_file_import(
            request,
            admin,
            knowledge_base_id=knowledge_base_id,
            request_key=request_key,
            file=file,
            title=title,
        )

    @router.post(
        "/document-imports/link",
        response_model=ResponseResult[ImportAcceptedData],
        status_code=202,
        summary="Queue an approved cloud document link for preview",
        responses=_IMPORT_CREATE_ERRORS,
    )
    def create_link_import(
        request: Request,
        body: CreateLinkImportRequest,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ImportAcceptedData]:
        try:
            row = _imports(request).create_link(
                admin_id=admin.id,
                **body.model_dump(),
                trace_id=_ensure_trace_id(request),
            )
            data = ImportAcceptedData(import_id=row.id, job_id=row.job_id)
            _audit(
                request,
                admin,
                action="create_document_import",
                resource_type="document_import",
                resource_id=row.id,
            )
            _close(request, commit=True)
        except ValueError:
            _close(request, commit=False)
            raise RequestValidationError(
                [
                    {
                        "loc": ["body", "url"],
                        "msg": "unsupported cloud document link",
                        "type": "value_error",
                    }
                ]
            ) from None
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.get(
        "/document-imports/{import_id}",
        response_model=ResponseResult[ImportStatusData],
        summary="Read an owned document import",
        responses=_IMPORT_READ_ERRORS | _IMPORT_ACCESS_ERRORS | _IMPORT_CONFLICT,
    )
    def get_document_import(
        import_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ImportStatusData]:
        service = _imports(request)
        try:
            row, job = service.get_owned(import_id, admin.id)
            state = import_state(row, job)
            preview = (
                service.read_preview(row, job) if state == "preview_ready" else None
            )
            cloud_preview = (
                CloudPreview.model_validate(row.cloud_snapshot_json)
                if preview is not None and row.cloud_snapshot_json is not None
                else None
            )
            result = job.result_json or {}
            failure = result.get("failure_reason")
            data = ImportStatusData(
                import_id=row.id,
                job_id=job.id,
                status=state,
                knowledge_base_id=row.knowledge_base_id,
                replacement=(
                    ReplacementTarget.model_validate(row.replacement_target_json)
                    if row.replacement_target_json is not None
                    else None
                ),
                filename=row.filename,
                title=row.title,
                size_bytes=row.size_bytes,
                expires_at=row.expires_at,
                failure_reason=(
                    failure if isinstance(failure, str) else "processing_failed"
                )
                if state == "failed"
                else None,
                chunk_config=row.chunk_config_json if preview else None,
                preview_fingerprint=row.preview_fingerprint if preview else None,
                chunk_count=len(preview.chunks) if preview else None,
                token_count=sum(chunk.token_count for chunk in preview.chunks)
                if preview
                else None,
                warnings=preview.warnings if preview else [],
                processing_phase=(
                    "ocr"
                    if state == "parsing"
                    and result.get("processing_attempt") == job.attempt
                    and result.get("processing_phase") == "ocr"
                    else None
                ),
                pdf_ocr=preview.pdf_ocr if preview else None,
                has_searchable_pdf=preview is not None
                and row.searchable_pdf_sha256 is not None
                and service.require_knowledge_base(row.knowledge_base_id).status
                == "active",
                source_url=cloud_preview.target.url if cloud_preview else None,
                input_type="link" if row.binding_id is not None else "file",
                receipt=(
                    ImportReceipt.model_validate(row.receipt_json)
                    if row.receipt_json is not None
                    else None
                ),
            )
        finally:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.get(
        "/document-imports/{import_id}/searchable-pdf",
        response_class=Response,
        summary="Download the searchable PDF for an owned import preview",
        responses=_PDF_DOWNLOAD_RESPONSES,
    )
    def download_import_pdf(
        import_id: Annotated[str, Path(min_length=1, max_length=128)],
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> Response:
        try:
            return _pdf_attachment(
                _imports(request).read_searchable_pdf(import_id, admin.id)
            )
        finally:
            _close(request, commit=False)

    @router.get(
        "/document-imports/{import_id}/chunks",
        response_model=ResponseResult[ImportChunksData],
        summary="Read a page of document import preview chunks",
        responses=_IMPORT_READ_ERRORS | _IMPORT_ACCESS_ERRORS | _IMPORT_CONFLICT,
    )
    def get_document_import_chunks(
        import_id: str,
        request: Request,
        offset: int = Query(0, ge=0),  # noqa: B008
        limit: int = Query(50, ge=1, le=200),  # noqa: B008
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ImportChunksData]:
        service = _imports(request)
        try:
            row, job = service.get_owned(import_id, admin.id)
            preview = service.read_preview(row, job)
            data = ImportChunksData(
                total=len(preview.chunks),
                offset=offset,
                limit=limit,
                items=preview.chunks[offset : offset + limit],
            )
        finally:
            _close(request, commit=False)
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.post(
        "/document-imports/{import_id}/commit",
        response_model=ResponseResult[ImportReceipt],
        summary="Commit an import preview into a ready revision",
        responses=_IMPORT_READ_ERRORS | _IMPORT_ACCESS_ERRORS | _IMPORT_CONFLICT,
    )
    def commit_document_import(
        import_id: str,
        body: CommitImportRequest,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ImportReceipt]:
        service = _imports(request)
        try:
            data = service.commit(import_id, admin.id, body.preview_fingerprint)
            _audit(
                request,
                admin,
                action="commit_document_import",
                resource_type="document",
                resource_id=data.document_id,
            )
            _close(request, commit=True)
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.post(
        "/document-imports/{import_id}/cancel",
        response_model=ResponseResult[CancelImportData],
        summary="Cancel parsing or discard an import preview",
        responses=_IMPORT_READ_ERRORS | _IMPORT_CONFLICT,
    )
    def cancel_document_import(
        import_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[CancelImportData]:
        try:
            state = _imports(request).cancel(import_id, admin.id)
            _audit(
                request,
                admin,
                action="cancel_document_import",
                resource_type="document_import",
                resource_id=import_id,
            )
            _close(request, commit=True)
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000,
            msg="success",
            trace_id=_ensure_trace_id(request),
            data=CancelImportData(status=state),
        )

    @router.post(
        "/document-previews",
        response_model=ResponseResult[PreviewData],
        summary="Upload a document preview",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | ADMIN_PAYLOAD_TOO_LARGE_RESPONSE
            | ADMIN_CONFLICT_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
        ),
    )
    async def create_document_preview(
        request: Request,
        knowledge_base_id: str = Form(...),  # noqa: B008
        file: UploadFile = File(...),  # noqa: B008
        title: str | None = Form(default=None),  # noqa: B008
        source_url: str | None = Form(default=None),  # noqa: B008
        target_tokens: int | None = Form(default=None),  # noqa: B008
        overlap_tokens: int | None = Form(default=None),  # noqa: B008
        min_tokens: int | None = Form(default=None),  # noqa: B008
        max_tokens: int | None = Form(default=None),  # noqa: B008
        strategy: str | None = Form(default=None),  # noqa: B008
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[PreviewData]:
        started = time.perf_counter()
        filename = file.filename or "upload.bin"
        # Client Content-Type is ignored; PreviewService derives MIME from
        # extension + UTF-8 + binary-feature rejection (not full sniffing).
        try:
            _validate_preview_form_fields(title=title, source_url=source_url)
            service = _service(request)
            max_bytes = int(request.app.state.settings.preview_max_bytes)
            content = await read_upload_capped(
                file,
                max_bytes=max_bytes,
            )
            fallback = service.effective_chunk_config(knowledge_base_id)
            try:
                config = _chunk_config_from_form(
                    target_tokens=target_tokens,
                    overlap_tokens=overlap_tokens,
                    min_tokens=min_tokens,
                    max_tokens=max_tokens,
                    strategy=strategy,
                    fallback=fallback,
                )
            except ValueError as exc:
                raise RequestValidationError(
                    [{"loc": ["body"], "msg": str(exc), "type": "value_error"}]
                ) from exc
            item = service.create_document_preview(
                admin_id=admin.id,
                knowledge_base_id=knowledge_base_id,
                filename=filename,
                content=content,
                media_type=None,
                config=config,
                title=title,
                source_url=source_url,
            )
            _audit(
                request,
                admin,
                action="create_preview",
                resource_type="document_preview",
                resource_id=item.preview_id,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
            data = _preview_data(item)
            _close(request, commit=True)
        except ValueError as exc:
            _close(request, commit=False)
            raise RequestValidationError(
                [{"loc": ["body"], "msg": str(exc), "type": "value_error"}]
            ) from exc
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.patch(
        "/document-previews/{preview_id}",
        response_model=ResponseResult[PreviewData],
        summary="Update document preview chunk config and reparse",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | ADMIN_CONFLICT_RESPONSE
        ),
    )
    def update_document_preview(
        preview_id: str,
        body: UpdatePreviewConfigRequest,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[PreviewData]:
        started = time.perf_counter()
        try:
            try:
                config = ChunkConfig(
                    target_tokens=body.target_tokens,
                    overlap_tokens=body.overlap_tokens,
                    min_tokens=body.min_tokens,
                    max_tokens=body.max_tokens,
                    strategy=body.strategy,  # type: ignore[arg-type]
                )
            except ValueError as exc:
                raise RequestValidationError(
                    [{"loc": ["body"], "msg": str(exc), "type": "value_error"}]
                ) from exc
            item = _service(request).update_document_preview_config(
                admin_id=admin.id,
                preview_id=preview_id,
                config=config,
            )
            _audit(
                request,
                admin,
                action="update_preview_config",
                resource_type="document_preview",
                resource_id=preview_id,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
            data = _preview_data(item)
            _close(request, commit=True)
        except ValueError as exc:
            _close(request, commit=False)
            raise RequestValidationError(
                [{"loc": ["body"], "msg": str(exc), "type": "value_error"}]
            ) from exc
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.post(
        "/document-previews/{preview_id}/commit",
        response_model=ResponseResult[UploadedDocumentData],
        summary="Commit a document preview into a ready revision",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | ADMIN_CONFLICT_RESPONSE
        ),
    )
    def commit_document_preview(
        preview_id: str,
        body: CommitPreviewRequest,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[UploadedDocumentData]:
        started = time.perf_counter()
        try:
            item = _service(request).commit_document_preview(
                admin_id=admin.id,
                preview_id=preview_id,
                content_hash=body.content_hash,
                chunk_config_hash=body.chunk_config_hash,
                title=body.title,
                source_url=body.source_url,
            )
            _audit(
                request,
                admin,
                action="commit_preview",
                resource_type="document",
                resource_id=item.document_id,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
            data = _uploaded_document_data(item)
            _close(request, commit=True)
        except ValueError as exc:
            _close(request, commit=False)
            raise RequestValidationError(
                [{"loc": ["body"], "msg": str(exc), "type": "value_error"}]
            ) from exc
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.delete(
        "/document-previews/{preview_id}",
        response_model=ResponseResult[PreviewDeletedData],
        summary="Delete a document preview",
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_NOT_FOUND_RESPONSE
            | ADMIN_CONFLICT_RESPONSE
        ),
    )
    def delete_document_preview(
        preview_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[PreviewDeletedData]:
        started = time.perf_counter()
        try:
            _service(request).delete_document_preview(
                admin_id=admin.id, preview_id=preview_id
            )
            _audit(
                request,
                admin,
                action="delete_preview",
                resource_type="document_preview",
                resource_id=preview_id,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
            data = PreviewDeletedData(preview_id=preview_id, deleted=True)
            _close(request, commit=True)
        except Exception:
            _close(request, commit=False)
            raise
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    @router.post(
        "/retrieval/inspect",
        response_model=ResponseResult[RetrievalInspectData],
        summary="Inspect retrieval diagnostics",
        description=(
            "Admin-only retrieval diagnostics. Reuses the production retriever "
            "and grounding path. candidate_k (1..50, default 20) is the per-child "
            "retriever candidate limit; total_candidates is the RRF-deduplicated "
            "fused count. item.score is the fusion score; equal scores use "
            "deterministic tie-breaking by chunk.position then chunk_id "
            "(not confidence). Keyword/vector channel scores are not returned. "
            "latency_ms covers the full diagnostic orchestration."
        ),
        responses=(
            ADMIN_UNAUTHORIZED_RESPONSE
            | ADMIN_VALIDATION_RESPONSE
            | _IMPORT_ACCESS_ERRORS
            | _openapi_example_response(
                "retrieval_inspect_example",
                "Synthetic retrieval inspect response",
                {
                    "code": 10000,
                    "msg": "success",
                    "trace_id": _SYNTHETIC_TRACE_ID,
                    "data": {
                        "answer": "RAGAnchor uses PostgreSQL.",
                        "citations": [
                            {
                                "document_id": "doc_example_handbook",
                                "revision_id": "rev_example_0001",
                                "title": "Handbook",
                                "source_url": "fixture://handbook",
                                "chunk_id": "doc_example_handbook-chunk-1",
                                "position": 1,
                                "snippet": "RAGAnchor uses PostgreSQL.",
                            }
                        ],
                        "no_answer": False,
                        "items": [
                            {
                                "document_id": "doc_example_handbook",
                                "revision_id": "rev_example_0001",
                                "title": "Handbook",
                                "source_url": "fixture://handbook",
                                "chunk_id": "doc_example_handbook-chunk-1",
                                "position": 1,
                                "snippet": "RAGAnchor uses PostgreSQL.",
                                "score": 0.2222,
                                "rank": 1,
                                "cited": True,
                            }
                        ],
                        "retriever_version": HYBRID_RETRIEVER_VERSION,
                        "total_candidates": 4,
                        "no_match": False,
                        "candidate_k": 20,
                        "top_k": 3,
                        "latency_ms": 12.5,
                        "embedding_provider": "fake",
                        "embedding_model_key": "fake-emb",
                        "embedding_version": "emb-example-v1",
                    },
                },
            )
        ),
    )
    def inspect_retrieval(
        body: RetrievalInspectRequest,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[RetrievalInspectData]:
        from rag_anchor.rag.diagnostics import RetrievalDiagnostics
        from rag_anchor.rag.query import QueryService

        started = time.perf_counter()
        query_service = request.app.state.query_service
        if not isinstance(query_service, QueryService):
            raise RuntimeError("query_service is not configured")
        require_retrieval_scope(
            request.state.db_session,
            request.app.state.settings,
            body.knowledge_base_id or query_service.default_knowledge_base_id,
        )
        inspection = RetrievalDiagnostics(query_service).inspect(
            body.question,
            body.top_k,
            candidate_k=body.candidate_k,
            knowledge_base_id=body.knowledge_base_id,
        )
        cited_ids = {citation.chunk_id for citation in inspection.citations}
        items = [
            DiagnosticItemData(
                document_id=item.chunk.document_id,
                revision_id=item.chunk.revision_id,
                title=item.chunk.title,
                source_url=item.chunk.source_url,
                chunk_id=item.chunk.chunk_id,
                position=item.chunk.position,
                snippet=item.chunk.text,
                score=item.score,
                rank=rank,
                cited=item.chunk.chunk_id in cited_ids,
            )
            for rank, item in enumerate(inspection.items, start=1)
        ]
        data = RetrievalInspectData(
            answer=inspection.answer,
            citations=[
                DiagnosticCitationData(
                    document_id=citation.document_id,
                    revision_id=citation.revision_id,
                    title=citation.title,
                    source_url=citation.source_url,
                    chunk_id=citation.chunk_id,
                    position=citation.position,
                    snippet=citation.snippet,
                )
                for citation in inspection.citations
            ],
            no_answer=inspection.no_answer,
            items=items,
            retriever_version=inspection.retriever_version,
            total_candidates=inspection.total_candidates,
            no_match=inspection.no_match,
            candidate_k=inspection.candidate_k,
            top_k=inspection.top_k,
            latency_ms=inspection.latency_ms,
            embedding_provider=inspection.embedding_provider,
            embedding_model_key=inspection.embedding_model_key,
            embedding_version=inspection.embedding_version,
        )
        _audit(
            request,
            admin,
            action="retrieval_inspect",
            resource_type="retrieval",
            resource_id=body.knowledge_base_id
            or getattr(query_service, "default_knowledge_base_id", "default"),
            latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
        )
        return ResponseResult(
            code=10000, msg="success", trace_id=_ensure_trace_id(request), data=data
        )

    return router
