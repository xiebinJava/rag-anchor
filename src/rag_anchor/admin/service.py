"""Admin catalog operations for knowledge bases and documents."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePath
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import Session, aliased

from rag_anchor.api.exceptions import (
    ConflictError,
    DocumentImportError,
    ResourceNotFoundError,
)
from rag_anchor.config import Settings, get_settings
from rag_anchor.db.models import (
    REPLACEMENT_READY,
    Chunk,
    Document,
    DocumentRetirement,
    DocumentRevision,
    DocumentRevisionInput,
    DocumentSourceContent,
    IndexVersion,
    KnowledgeBase,
    KnowledgeSourceBinding,
)
from rag_anchor.db.repositories import (
    SqlAlchemyDocumentRepository,
    SqlAlchemyKnowledgeBaseChunkConfigRepository,
    SqlAlchemySourceContentRepository,
    lock_knowledge_base,
)
from rag_anchor.documents.chunk_config import (
    ChunkConfig,
    default_token_counter,
    is_chunk_config_replayable,
)
from rag_anchor.documents.chunking import StructureChunker
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.documents.models import ReadyRevisionResult, SourceDocument
from rag_anchor.documents.parsers import (
    REPLACEMENT_TEXT_PARSER_VERSION,
    SUPPORTED_EXTENSIONS,
    EmptyDocumentError,
    UnsupportedDocumentError,
    content_hash,
    parse_source,
    replacement_text_hash,
)
from rag_anchor.rag.readiness import clear_ready_cache, published_document_ids
from rag_anchor.sources.cloud_access import (
    require_document_access,
    retire_binding,
)
from rag_anchor.sources.cloud_docs import CLOUD_SOURCE_TYPE
from rag_anchor.uploads.models import UploadedSource
from rag_anchor.uploads.service import (
    PreviewConflictError,
    PreviewNotFoundError,
    PreviewService,
    PreviewValidationError,
    decode_text_upload,
)

logger = logging.getLogger("rag_anchor.admin")


@dataclass(frozen=True, slots=True)
class KnowledgeBaseSummary:
    id: str
    name: str
    description: str
    status: str
    active_index_version_id: str | None
    document_count: int
    chunk_count: int
    token_count: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class DocumentSummary:
    id: str
    knowledge_base_id: str
    title: str
    source_type: str
    external_id: str
    source_url: str
    active_revision_id: str | None
    active_revision_status: str | None
    updated_at: datetime
    retirement_status: Literal["inactive", "soft_deleted"] | None = None
    ready_revision_id: str | None = None
    tags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ChunkConfigView:
    chunk_config: dict[str, object]
    chunk_config_hash: str
    updated_by: str | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class IndexVersionSummary:
    id: str
    knowledge_base_id: str
    embedding_version: str
    model_key: str
    chunk_config_hash: str
    status: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class IndexVersionListPage:
    total: int
    offset: int
    limit: int
    items: tuple[IndexVersionSummary, ...]


@dataclass(frozen=True, slots=True)
class DocumentListPage:
    total: int
    offset: int
    limit: int
    items: tuple[DocumentSummary, ...]


@dataclass(frozen=True, slots=True)
class RevisionSummary:
    id: str
    status: str
    content_hash: str
    chunk_count: int
    created_at: datetime
    chunk_config_hash: str
    chunk_config_json: dict[str, Any] | None
    config_replayable: bool
    reparse_id: str | None = None
    has_searchable_pdf: bool = False


@dataclass(frozen=True, slots=True)
class ReparsedDocument:
    document_id: str
    revision_id: str
    chunk_count: int
    reparse_id: str
    status: Literal["ready"] = "ready"


@dataclass(frozen=True, slots=True)
class ChunkSummary:
    id: str
    revision_id: str
    position: int
    text: str
    token_count: int
    metadata: dict[str, Any]


@dataclass(frozen=True, slots=True)
class CitationLocation:
    knowledge_base_id: str
    document_id: str
    revision_id: str
    chunk_id: str
    position: int


@dataclass(frozen=True, slots=True)
class RevisionChunksPage:
    revision_id: str
    total: int
    offset: int
    limit: int
    items: tuple[ChunkSummary, ...]


DocumentReparseStatus = Literal[
    "available",
    "unsupported_format",
    "no_active_revision",
    "knowledge_base_inactive",
    "source_unavailable",
    "source_too_large",
]


@dataclass(frozen=True, slots=True)
class DocumentDetail:
    document: DocumentSummary
    revisions: tuple[RevisionSummary, ...]
    active_index_version_id: str | None
    active_index_status: str | None
    reparse_status: DocumentReparseStatus


@dataclass(frozen=True, slots=True)
class SourceBindingRecord:
    id: str
    knowledge_base_id: str
    source_type: str
    source_space_id: str
    source_root_id: str | None
    enabled: bool
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class PreviewChunkView:
    position: int
    content: str
    token_count: int
    heading_path: tuple[str, ...]
    structure_type: str


@dataclass(frozen=True, slots=True)
class PreviewView:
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
    warnings: tuple[str, ...]
    chunks: tuple[PreviewChunkView, ...]


@dataclass(frozen=True, slots=True)
class UploadedDocumentView:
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


def find_citation_chunk(
    session: Session, knowledge_base_id: str, document_id: str, chunk_id: str
) -> tuple[Chunk, str] | None:
    """Apply document ownership and revision lifecycle rules to a saved citation."""
    active = aliased(DocumentRevision)
    statement = (
        select(Chunk, Document.source_type)
        .join(DocumentRevision, DocumentRevision.id == Chunk.revision_id)
        .join(Document, Document.id == DocumentRevision.document_id)
        .join(active, Document.active_revision_id == active.id)
        .where(
            Chunk.id == chunk_id,
            Document.id == document_id,
            Document.knowledge_base_id == knowledge_base_id,
            active.document_id == Document.id,
            active.status == "active",
            DocumentRevision.status != "purged",
        )
    )
    row = session.execute(statement).one_or_none()
    return (row[0], row[1]) if row is not None else None


class AdminCatalogService:
    """Read and lifecycle operations for the admin control plane."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self._session = session
        self._settings = settings or get_settings()

    def _knowledge_base_counts(
        self,
        knowledge_base_id: str | None = None,
    ) -> dict[str, tuple[int, int, int]]:
        purged_document_ids = (
            select(DocumentRevision.document_id)
            .group_by(DocumentRevision.document_id)
            .having(func.bool_and(DocumentRevision.status == "purged"))
        )
        statement = (
            select(
                Document.knowledge_base_id,
                func.count(func.distinct(Document.id)),
                func.count(Chunk.id),
                func.coalesce(func.sum(Chunk.token_count), 0),
            )
            .select_from(Document)
            .outerjoin(
                DocumentRevision,
                and_(
                    DocumentRevision.id == Document.active_revision_id,
                    DocumentRevision.document_id == Document.id,
                ),
            )
            .outerjoin(Chunk, Chunk.revision_id == DocumentRevision.id)
            .where(
                or_(
                    Document.active_revision_id.is_not(None),
                    Document.id.not_in(purged_document_ids),
                )
            )
            .group_by(Document.knowledge_base_id)
        )
        if knowledge_base_id is not None:
            statement = statement.where(Document.knowledge_base_id == knowledge_base_id)
        rows = self._session.execute(statement).all()
        return {
            kb_id: (int(document_count), int(chunk_count), int(token_count))
            for kb_id, document_count, chunk_count, token_count in rows
        }

    def list_knowledge_bases(self) -> list[KnowledgeBaseSummary]:
        rows = self._session.scalars(
            select(KnowledgeBase).order_by(KnowledgeBase.created_at.asc())
        ).all()
        counts = self._knowledge_base_counts()
        out: list[KnowledgeBaseSummary] = []
        for kb in rows:
            document_count, chunk_count, token_count = counts.get(kb.id, (0, 0, 0))
            out.append(
                KnowledgeBaseSummary(
                    id=kb.id,
                    name=kb.name,
                    description=kb.description,
                    status=kb.status,
                    active_index_version_id=kb.active_index_version_id,
                    document_count=document_count,
                    chunk_count=chunk_count,
                    token_count=token_count,
                    created_at=kb.created_at,
                )
            )
        return out

    def create_knowledge_base(
        self,
        *,
        name: str,
        description: str = "",
    ) -> KnowledgeBaseSummary:
        cleaned_name = name.strip()
        cleaned_description = description.strip()
        if not cleaned_name:
            raise ValueError("name must not be empty")
        name_clash = self._session.scalar(
            select(KnowledgeBase).where(KnowledgeBase.name == cleaned_name)
        )
        if name_clash is not None:
            raise ConflictError(f"knowledge base name already exists: {cleaned_name}")

        generated_id = self._session.scalar(
            text("SELECT nextval('knowledge_base_id_seq')")
        )
        if generated_id is None:
            raise RuntimeError("knowledge base id sequence returned no value")
        kb = KnowledgeBase(
            id=str(generated_id),
            name=cleaned_name,
            description=cleaned_description,
            status="active",
        )
        self._session.add(kb)
        self._session.flush()
        SqlAlchemyKnowledgeBaseChunkConfigRepository(self._session).upsert(
            knowledge_base_id=kb.id,
            config=self._settings.chunk_config(),
            updated_by="system",
        )
        logger.info(
            "admin_knowledge_base_created",
            extra={"resource_type": "knowledge_base", "resource_id": kb.id},
        )
        return KnowledgeBaseSummary(
            id=kb.id,
            name=kb.name,
            description=kb.description,
            status=kb.status,
            active_index_version_id=kb.active_index_version_id,
            document_count=0,
            chunk_count=0,
            token_count=0,
            created_at=kb.created_at,
        )

    def deactivate_knowledge_base(self, kb_id: str) -> KnowledgeBaseSummary:
        kb = self._session.get(KnowledgeBase, kb_id)
        if kb is None:
            raise ResourceNotFoundError(f"knowledge base not found: {kb_id}")
        if kb.status != "inactive":
            kb.status = "inactive"
            self._session.flush()
            clear_ready_cache()
            logger.info(
                "admin_knowledge_base_deactivated",
                extra={"resource_type": "knowledge_base", "resource_id": kb.id},
            )
        document_count, chunk_count, token_count = self._knowledge_base_counts(
            kb.id
        ).get(kb.id, (0, 0, 0))
        return KnowledgeBaseSummary(
            id=kb.id,
            name=kb.name,
            description=kb.description,
            status=kb.status,
            active_index_version_id=kb.active_index_version_id,
            document_count=document_count,
            chunk_count=chunk_count,
            token_count=token_count,
            created_at=kb.created_at,
        )

    _DOCUMENT_STATUSES = frozenset(
        {"", "pending", "ready", "active", "failed", "inactive", "purged"}
    )

    def get_knowledge_base(self, kb_id: str) -> KnowledgeBaseSummary:
        kb = self._session.get(KnowledgeBase, kb_id)
        if kb is None:
            raise ResourceNotFoundError(f"knowledge base not found: {kb_id}")
        document_count, chunk_count, token_count = self._knowledge_base_counts(
            kb.id
        ).get(kb.id, (0, 0, 0))
        return KnowledgeBaseSummary(
            id=kb.id,
            name=kb.name,
            description=kb.description,
            status=kb.status,
            active_index_version_id=kb.active_index_version_id,
            document_count=document_count,
            chunk_count=chunk_count,
            token_count=token_count,
            created_at=kb.created_at,
        )

    def get_chunk_config(self, kb_id: str) -> ChunkConfigView:
        kb = self._session.get(KnowledgeBase, kb_id)
        if kb is None:
            raise ResourceNotFoundError(f"knowledge base not found: {kb_id}")
        stored = SqlAlchemyKnowledgeBaseChunkConfigRepository(self._session).get(kb_id)
        if stored is not None:
            return ChunkConfigView(
                chunk_config=stored.config.to_json_dict(),
                chunk_config_hash=stored.config_hash,
                updated_by=stored.updated_by,
                updated_at=stored.updated_at,
            )
        config = self._settings.chunk_config()
        return ChunkConfigView(
            chunk_config=config.to_json_dict(),
            chunk_config_hash=config.stable_hash(),
            updated_by=None,
            updated_at=None,
        )

    def update_chunk_config(
        self,
        kb_id: str,
        *,
        config: ChunkConfig,
        updated_by: str,
    ) -> ChunkConfigView:
        kb = self._session.get(KnowledgeBase, kb_id)
        if kb is None:
            raise ResourceNotFoundError(f"knowledge base not found: {kb_id}")
        # Updates KB default only; never rewrites historical revision JSON/hash.
        stored = SqlAlchemyKnowledgeBaseChunkConfigRepository(self._session).upsert(
            knowledge_base_id=kb_id,
            config=config,
            updated_by=updated_by,
        )
        logger.info(
            "admin_knowledge_base_chunk_config_updated",
            extra={"resource_type": "knowledge_base", "resource_id": kb_id},
        )
        return ChunkConfigView(
            chunk_config=stored.config.to_json_dict(),
            chunk_config_hash=stored.config_hash,
            updated_by=stored.updated_by,
            updated_at=stored.updated_at,
        )

    def list_index_versions(
        self,
        kb_id: str,
        *,
        status: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> IndexVersionListPage:
        if offset < 0:
            raise ValueError("offset must be >= 0")
        if limit < 1 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        kb = self._session.get(KnowledgeBase, kb_id)
        if kb is None:
            raise ResourceNotFoundError(f"knowledge base not found: {kb_id}")
        filters = [IndexVersion.knowledge_base_id == kb_id]
        if status is not None and status != "":
            filters.append(IndexVersion.status == status)
        total = int(
            self._session.scalar(
                select(func.count()).select_from(IndexVersion).where(*filters)
            )
            or 0
        )
        rows = self._session.scalars(
            select(IndexVersion)
            .where(*filters)
            .order_by(IndexVersion.created_at.desc(), IndexVersion.id.desc())
            .offset(offset)
            .limit(limit)
        ).all()
        items = tuple(
            IndexVersionSummary(
                id=row.id,
                knowledge_base_id=row.knowledge_base_id,
                embedding_version=row.embedding_version,
                model_key=row.model_key,
                chunk_config_hash=row.chunk_config_hash,
                status=row.status,
                created_at=row.created_at,
            )
            for row in rows
        )
        return IndexVersionListPage(
            total=total, offset=offset, limit=limit, items=items
        )

    def list_documents(
        self,
        kb_id: str,
        *,
        query: str | None = None,
        status: str | None = None,
        include_soft_deleted: bool = False,
        tag: str | None = None,
        published_only: bool = False,
        offset: int = 0,
        limit: int = 50,
    ) -> DocumentListPage:
        if offset < 0:
            raise ValueError("offset must be >= 0")
        if limit < 1 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        if status is not None and status not in self._DOCUMENT_STATUSES:
            raise ValueError(f"invalid document status: {status}")
        kb = self._session.get(KnowledgeBase, kb_id)
        if kb is None:
            raise ResourceNotFoundError(f"knowledge base not found: {kb_id}")

        statement = select(Document).where(Document.knowledge_base_id == kb_id)
        if tag is not None:
            statement = statement.where(Document.tags.contains([tag]))
        if published_only:
            index_id = kb.active_index_version_id
            if kb.status != "active" or index_id is None:
                return DocumentListPage(total=0, offset=offset, limit=limit, items=())
            statement = statement.where(
                Document.id.in_(published_document_ids(kb_id, index_id))
            )
        docs = self._session.scalars(
            statement.order_by(Document.updated_at.desc(), Document.id.desc())
        ).all()
        ready_revisions = SqlAlchemyDocumentRepository(
            self._session
        ).list_ready_revision_ids(kb_id)

        filtered: list[DocumentSummary] = []
        needle = (query or "").strip().lower()
        for doc in docs:
            if needle and needle not in doc.title.lower():
                continue
            summary = self._document_summary(
                doc, ready_revision_id=ready_revisions.get(doc.id)
            )
            if summary.retirement_status == "soft_deleted" and not include_soft_deleted:
                continue
            if status == "":
                if summary.active_revision_status is not None:
                    continue
            elif status == "ready":
                if summary.ready_revision_id is None:
                    continue
            elif status is not None:
                filter_status = (
                    "purged"
                    if summary.retirement_status == "soft_deleted"
                    else summary.retirement_status or summary.active_revision_status
                )
                if status != filter_status:
                    continue
            filtered.append(summary)

        total = len(filtered)
        page_items = tuple(filtered[offset : offset + limit])
        return DocumentListPage(
            total=total, offset=offset, limit=limit, items=page_items
        )

    def update_document_tags(
        self, document_id: str, *, tags: list[str], expected_tags: list[str]
    ) -> DocumentSummary:
        document = self._session.get(Document, document_id)
        if document is None:
            raise ResourceNotFoundError("document not found")
        kb = lock_knowledge_base(self._session, document.knowledge_base_id)
        if kb is None or kb.status != "active":
            raise DocumentImportError("document_tags_unavailable", 409)

        self._session.refresh(document)
        publication = SqlAlchemyDocumentRepository(
            self._session
        ).get_document_publication(document_id)
        if publication is None:
            raise ResourceNotFoundError("document not found")
        summary = self._document_summary(
            document, ready_revision_id=publication.ready_revision_id
        )
        if publication.retired or summary.retirement_status is not None:
            raise DocumentImportError("document_tags_unavailable", 409)
        desired = sorted(tags)
        if document.tags == desired:
            return summary
        if document.tags != sorted(expected_tags):
            raise DocumentImportError("document_tags_changed", 409)
        document.tags = desired
        self._session.flush()
        return self._document_summary(
            document, ready_revision_id=publication.ready_revision_id
        )

    def get_document(self, document_id: str) -> DocumentDetail:
        loaded = SqlAlchemyDocumentRepository(self._session).get_document_publication(
            document_id
        )
        if loaded is None:
            raise ResourceNotFoundError(f"document not found: {document_id}")
        document = loaded.document
        kb = loaded.knowledge_base
        index_id = kb.active_index_version_id if kb is not None else None
        active = next(
            (
                item
                for item in document.revisions
                if item.id == document.active_revision_id
            ),
            None,
        )
        reparse_status, _ = self._reparse_source(
            document, active, kb, retired=loaded.retired
        )
        revisions = tuple(
            RevisionSummary(
                id=rev.id,
                status="ready" if rev.status == REPLACEMENT_READY else rev.status,
                content_hash=rev.content_hash,
                chunk_count=len(rev.chunks),
                created_at=rev.created_at,
                chunk_config_hash=rev.chunk_config_hash,
                chunk_config_json=(
                    dict(rev.chunk_config_json)
                    if rev.chunk_config_json is not None
                    else None
                ),
                config_replayable=is_chunk_config_replayable(
                    rev.chunk_config_json, rev.chunk_config_hash
                ),
                reparse_id=rev.reparse_id if rev.status == "ready" else None,
                has_searchable_pdf=rev.id in loaded.searchable_pdf_revisions,
            )
            for rev in sorted(document.revisions, key=lambda item: item.created_at)
        )
        return DocumentDetail(
            document=self._document_summary(
                document,
                revision_statuses={revision.status for revision in revisions},
                ready_revision_id=loaded.ready_revision_id,
            ),
            revisions=revisions,
            active_index_version_id=index_id,
            active_index_status=loaded.index_status,
            reparse_status=reparse_status,
        )

    def get_searchable_pdf(self, document_id: str, revision_id: str) -> bytes:
        content = self._session.scalar(
            SqlAlchemyDocumentRepository.searchable_pdf_inputs(document_id)
            .where(DocumentRevisionInput.revision_id == revision_id)
            .with_only_columns(DocumentRevisionInput.searchable_pdf_bytes)
        )
        if content is None:
            raise ResourceNotFoundError("searchable PDF not found")
        return content

    def _reparse_source(
        self,
        document: Document,
        active: DocumentRevision | None,
        kb: KnowledgeBase | None,
        *,
        retired: bool | None = None,
    ) -> tuple[DocumentReparseStatus, str | None]:
        if document.source_type != "upload":
            return "unsupported_format", None
        if kb is None or kb.status != "active":
            return "knowledge_base_inactive", None
        if (
            active is None
            or active.document_id != document.id
            or active.status != "active"
        ):
            return "no_active_revision", None
        if retired is None:
            retired = self._session.get(DocumentRetirement, document.id) is not None
        if retired:
            return "no_active_revision", None

        file_format = self._session.scalar(
            select(DocumentRevisionInput.file_format).where(
                DocumentRevisionInput.revision_id == active.id
            )
        )
        if file_format is not None and "." + file_format not in SUPPORTED_EXTENSIONS:
            return "unsupported_format", None

        # Upload identities are UUIDs. The active chunks retain the parser's filename.
        metadata = self._session.scalar(
            select(Chunk.metadata_json).where(
                Chunk.revision_id == active.id, Chunk.position == 0
            )
        )
        filename = (metadata or {}).get("filename")
        if not isinstance(filename, str) or not filename:
            return "source_unavailable", None
        if PurePath(filename).suffix.lower() not in SUPPORTED_EXTENSIONS:
            return "unsupported_format", None

        if file_format is not None:
            size = self._session.scalar(
                select(func.octet_length(DocumentRevisionInput.content_bytes)).where(
                    DocumentRevisionInput.revision_id == active.id
                )
            )
        else:
            size = self._session.scalar(
                select(func.octet_length(DocumentSourceContent.content)).where(
                    DocumentSourceContent.document_id == document.id,
                    DocumentSourceContent.content_hash == active.content_hash,
                    DocumentSourceContent.encoding == "utf-8",
                )
            )
        if size is None:
            return "source_unavailable", None
        if size > self._settings.preview_max_bytes:
            return "source_too_large", None
        return "available", filename

    def reparse_document(
        self,
        document_id: str,
        *,
        expected_active_revision_id: str,
        expected_chunk_config_hash: str,
    ) -> ReparsedDocument:
        document = self._session.get(Document, document_id)
        if document is None:
            raise ResourceNotFoundError(f"document not found: {document_id}")

        # Reload the source revision under the retirement and publishing lock.
        kb = lock_knowledge_base(self._session, document.knowledge_base_id)
        self._session.refresh(document)
        active = (
            self._session.get(DocumentRevision, document.active_revision_id)
            if document.active_revision_id is not None
            else None
        )
        status, filename = self._reparse_source(document, active, kb)
        if status != "available" or active is None or filename is None:
            raise ConflictError(f"document reparse unavailable: {status}")
        if active.id != expected_active_revision_id:
            raise ConflictError("active document revision changed")

        config = self.effective_chunk_config(document.knowledge_base_id)
        config_hash = config.stable_hash()
        if config_hash != expected_chunk_config_hash:
            raise ConflictError("knowledge base chunk config changed")
        if active.chunk_config_hash == config_hash:
            raise ConflictError("active document already uses the default chunk config")

        saved_input = self._session.get(DocumentRevisionInput, active.id)
        if saved_input is not None:
            try:
                content = decode_text_upload(saved_input.content_bytes)
            except PreviewValidationError as exc:
                raise ConflictError(
                    "document reparse unavailable: source_unavailable"
                ) from exc
        else:
            stored = SqlAlchemySourceContentRepository(self._session).get(document.id)
            content = stored.content if stored else ""
        digest = (
            replacement_text_hash(content, saved_input.file_format)
            if saved_input is not None
            and saved_input.parser_version == REPLACEMENT_TEXT_PARSER_VERSION
            else content_hash(content)
        )
        if not content or digest != active.content_hash:
            raise ConflictError("document reparse unavailable: source_unavailable")

        repository = SqlAlchemyDocumentRepository(self._session)
        ready = self._session.scalars(
            select(DocumentRevision).where(
                DocumentRevision.document_id == document.id,
                DocumentRevision.status.in_(("ready", REPLACEMENT_READY)),
            )
        ).all()
        if any(
            item.status == REPLACEMENT_READY or item.content_hash != active.content_hash
            for item in ready
        ):
            raise ConflictError(
                "document has different source content awaiting publication"
            )
        matching = repository.find_revision_by_build_identity(
            document.id, active.content_hash, config_hash
        )
        if matching is not None:
            # A retry or return to an earlier config keeps the saved chunks immutable.
            if (
                matching.status not in {"ready", "inactive", "failed"}
                or not matching.config_replayable
            ):
                raise ConflictError("matching document revision is unavailable")
            chunks = repository.list_chunks(matching.id)
            if not chunks:
                raise ConflictError("matching document revision is unavailable")
            if matching.status != "ready":
                repository.set_revision_status(matching.id, "ready")
            result = ReadyRevisionResult(
                document_id=document.id,
                revision_id=matching.id,
                chunk_count=len(chunks),
                status="ready",
            )

        else:
            source = SourceDocument(
                source_type=document.source_type,
                external_id=document.external_id,
                title=document.title,
                source_url=document.source_url,
                content=content,
                source_updated_at=active.source_updated_at,
                metadata={"filename": filename, "source_type": document.source_type},
            )
            try:
                result = DefaultIngestionService.create(self._session, config).ingest(
                    source, document.knowledge_base_id, content_hash=digest
                )
            except ValueError as exc:
                raise ConflictError("document source cannot be reparsed") from exc

        # A revived revision gets a fresh approval identity. A queued job for
        # an earlier approval must not pick up the revived candidate.
        revision = self._session.get(DocumentRevision, result.revision_id)
        assert revision is not None
        revision.replacement_base_revision_id = None
        if (
            saved_input is not None
            and self._session.get(DocumentRevisionInput, revision.id) is None
        ):
            self._session.add(
                DocumentRevisionInput(
                    revision_id=revision.id,
                    file_format=saved_input.file_format,
                    content_bytes=saved_input.content_bytes,
                    source_digest=saved_input.source_digest,
                    parser_version=saved_input.parser_version,
                    normalized_json=saved_input.normalized_json,
                )
            )
        if (
            matching is None
            or matching.status != "ready"
            or revision.reparse_id is None
        ):
            revision.reparse_id = str(uuid4())
        for previous in ready:
            if previous.id != revision.id:
                previous.status = "inactive"
        return ReparsedDocument(
            document_id=result.document_id,
            revision_id=result.revision_id,
            chunk_count=result.chunk_count,
            reparse_id=revision.reparse_id,
        )

    def withdraw_reparse(self, document_id: str, reparse_id: str) -> str:
        document = self._session.get(Document, document_id)
        if document is None:
            raise ResourceNotFoundError(f"document not found: {document_id}")
        lock_knowledge_base(self._session, document.knowledge_base_id)
        candidate = SqlAlchemyDocumentRepository(self._session).get_reparse_candidate(
            document.knowledge_base_id, reparse_id
        )
        if candidate is None or candidate.document_id != document_id:
            raise ConflictError("reparse candidate is no longer available")
        candidate.status = "inactive"
        return candidate.id

    def deactivate_document(self, document_id: str) -> DocumentSummary:
        return self._retire_document(document_id, "inactive")

    def soft_delete_document(self, document_id: str) -> DocumentSummary:
        return self._retire_document(document_id, "purged")

    def _retire_document(
        self, document_id: str, status: Literal["inactive", "purged"]
    ) -> DocumentSummary:
        document = self._session.get(Document, document_id)
        if document is None:
            raise ResourceNotFoundError(f"document not found: {document_id}")

        # Share the publisher's lock and reload the state it may have changed.
        lock_knowledge_base(self._session, document.knowledge_base_id)
        self._session.refresh(document)
        revisions = self._session.scalars(
            select(DocumentRevision)
            .where(DocumentRevision.document_id == document_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
        if not revisions:
            raise ConflictError("document has no revisions")

        changed = document.active_revision_id is not None
        for revision in revisions:
            if revision.status not in (status, "purged"):
                revision.status = status
                changed = True
        document.active_revision_id = None
        retirement = self._session.get(DocumentRetirement, document.id)
        if changed or retirement is None:
            now = datetime.now(UTC)
            document.updated_at = now
            if retirement is None:
                self._session.add(
                    DocumentRetirement(document_id=document.id, retired_at=now)
                )
            else:
                retirement.retired_at = now
        self._session.flush()
        logger.info(
            "admin_document_deactivated"
            if status == "inactive"
            else "admin_document_soft_deleted",
            extra={"resource_type": "document", "resource_id": document.id},
        )
        return self._document_summary(
            document, revision_statuses={revision.status for revision in revisions}
        )

    def get_citation_location(
        self, knowledge_base_id: str, document_id: str, chunk_id: str
    ) -> CitationLocation:
        row = find_citation_chunk(
            self._session, knowledge_base_id, document_id, chunk_id
        )
        if row is None:
            raise ResourceNotFoundError("citation chunk not found")
        chunk, source_type = row
        revision_id, position = chunk.revision_id, chunk.position
        require_document_access(self._session, self._settings, document_id, revision_id)
        # The cloud access probe releases its read transaction before fetching.
        if (
            source_type == CLOUD_SOURCE_TYPE
            and find_citation_chunk(
                self._session, knowledge_base_id, document_id, chunk_id
            )
            is None
        ):
            raise ResourceNotFoundError("citation chunk not found")
        return CitationLocation(
            knowledge_base_id=knowledge_base_id,
            document_id=document_id,
            revision_id=revision_id,
            chunk_id=chunk_id,
            position=position,
        )

    def list_revision_chunks(
        self,
        revision_id: str,
        *,
        offset: int = 0,
        limit: int = 50,
    ) -> RevisionChunksPage:
        if offset < 0:
            raise ValueError("offset must be >= 0")
        if limit < 1 or limit > 200:
            raise ValueError("limit must be between 1 and 200")
        revision = self._session.get(DocumentRevision, revision_id)
        if revision is None:
            raise ResourceNotFoundError(f"revision not found: {revision_id}")
        require_document_access(
            self._session, self._settings, revision.document_id, revision_id
        )
        total = int(
            self._session.scalar(
                select(func.count())
                .select_from(Chunk)
                .where(Chunk.revision_id == revision_id)
            )
            or 0
        )
        rows = self._session.scalars(
            select(Chunk)
            .where(Chunk.revision_id == revision_id)
            .order_by(Chunk.position.asc(), Chunk.id.asc())
            .offset(offset)
            .limit(limit)
        ).all()
        items = tuple(
            ChunkSummary(
                id=row.id,
                revision_id=row.revision_id,
                position=row.position,
                text=row.text,
                token_count=row.token_count,
                metadata=dict(row.metadata_json or {}),
            )
            for row in rows
        )
        return RevisionChunksPage(
            revision_id=revision_id,
            total=total,
            offset=offset,
            limit=limit,
            items=items,
        )

    def list_source_bindings(self, kb_id: str) -> list[SourceBindingRecord]:
        kb = self._session.get(KnowledgeBase, kb_id)
        if kb is None:
            raise ResourceNotFoundError(f"knowledge base not found: {kb_id}")
        rows = self._session.scalars(
            select(KnowledgeSourceBinding)
            .where(
                KnowledgeSourceBinding.knowledge_base_id == kb_id,
                KnowledgeSourceBinding.deleted_at.is_(None),
            )
            .order_by(KnowledgeSourceBinding.created_at.asc())
        ).all()
        return [self._binding_record(row) for row in rows]

    def replace_source_bindings(
        self,
        kb_id: str,
        bindings: list[tuple[str, str, str | None, bool]],
    ) -> list[SourceBindingRecord]:
        """Replace bindings while preserving a cloud scope when replayed."""

        kb = lock_knowledge_base(self._session, kb_id)
        if kb is None:
            raise ResourceNotFoundError(f"knowledge base not found: {kb_id}")
        cleaned = [
            (
                source_type.strip(),
                space_id.strip(),
                root_id.strip() or None if root_id else None,
                enabled,
            )
            for source_type, space_id, root_id, enabled in bindings
        ]
        if any(
            not source_type or not space_id for source_type, space_id, _, _ in cleaned
        ):
            raise ValueError("source_type and source_space_id are required")
        cloud = [item for item in cleaned if item[0] == CLOUD_SOURCE_TYPE]
        if len(cloud) > 1:
            raise ValueError(
                "only one cloud document binding is allowed per knowledge base"
            )

        # Soft-delete so historical runs and source references retain their binding.
        now = datetime.now(UTC)
        existing = self._session.scalars(
            select(KnowledgeSourceBinding).where(
                KnowledgeSourceBinding.knowledge_base_id == kb_id,
                KnowledgeSourceBinding.deleted_at.is_(None),
            )
        ).all()
        retained = None
        for row in existing:
            if row.source_type == CLOUD_SOURCE_TYPE:
                current = (
                    row.source_type,
                    row.source_space_id,
                    row.source_root_id,
                    row.enabled,
                )
                if current in cloud and retained is None:
                    retained = row
                    continue
                retire_binding(self._session, row.id, now)
            row.deleted_at = now
            row.enabled = False
        self._session.flush()
        created: list[KnowledgeSourceBinding] = []
        for source_type, space_id, root_id, enabled in cleaned:
            if source_type == CLOUD_SOURCE_TYPE and retained is not None:
                created.append(retained)
                continue
            row = KnowledgeSourceBinding(
                id=str(uuid4()),
                knowledge_base_id=kb_id,
                source_type=source_type,
                source_space_id=space_id,
                source_root_id=root_id,
                enabled=enabled,
                deleted_at=None,
            )
            self._session.add(row)
            created.append(row)
        self._session.flush()
        logger.info(
            "admin_source_bindings_replaced",
            extra={
                "resource_type": "knowledge_base",
                "resource_id": kb_id,
                "binding_count": len(created),
            },
        )
        return [self._binding_record(row) for row in created]

    def _binding_record(self, row: KnowledgeSourceBinding) -> SourceBindingRecord:
        return SourceBindingRecord(
            id=row.id,
            knowledge_base_id=row.knowledge_base_id,
            source_type=row.source_type,
            source_space_id=row.source_space_id,
            source_root_id=row.source_root_id,
            enabled=row.enabled,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    def _document_summary(
        self,
        document: Document,
        *,
        revision_statuses: set[str] | None = None,
        ready_revision_id: str | None = None,
    ) -> DocumentSummary:
        status: str | None = None
        retirement_status: Literal["inactive", "soft_deleted"] | None = None
        if document.active_revision_id is not None:
            revision = self._session.get(DocumentRevision, document.active_revision_id)
            status = revision.status if revision is not None else None
        else:
            if revision_statuses is None:
                revision_statuses = set(
                    self._session.scalars(
                        select(DocumentRevision.status)
                        .where(DocumentRevision.document_id == document.id)
                        .distinct()
                    )
                )
            if revision_statuses == {"purged"}:
                retirement_status = "soft_deleted"
            elif "inactive" in revision_statuses and revision_statuses.isdisjoint(
                {"pending", "ready", "active"}
            ):
                retirement_status = "inactive"
        return DocumentSummary(
            id=document.id,
            knowledge_base_id=document.knowledge_base_id,
            title=document.title,
            source_type=document.source_type,
            external_id=document.external_id,
            source_url=document.source_url,
            active_revision_id=document.active_revision_id,
            active_revision_status=status,
            updated_at=document.updated_at,
            retirement_status=retirement_status,
            ready_revision_id=ready_revision_id if retirement_status is None else None,
            tags=tuple(document.tags),
        )

    def create_document_preview(
        self,
        *,
        admin_id: str,
        knowledge_base_id: str,
        filename: str,
        content: bytes,
        media_type: str | None,
        config: ChunkConfig | None = None,
        title: str | None = None,
        source_url: str | None = None,
    ) -> PreviewView:
        kb = self._require_active_kb(knowledge_base_id)
        del kb
        resolved = config or self.effective_chunk_config(knowledge_base_id)
        try:
            record = self._previews().create(
                admin_id=admin_id,
                knowledge_base_id=knowledge_base_id,
                filename=filename,
                content=content,
                media_type=media_type,
                config=resolved,
                title=title,
                source_url=source_url,
            )
        except PreviewValidationError as exc:
            raise ValueError(str(exc)) from exc
        return self._build_preview_view(admin_id=admin_id, preview_id=record.id)

    def update_document_preview_config(
        self,
        *,
        admin_id: str,
        preview_id: str,
        config: ChunkConfig,
    ) -> PreviewView:
        try:
            self._previews().update_config(preview_id, admin_id=admin_id, config=config)
        except PreviewNotFoundError as exc:
            raise ResourceNotFoundError(str(exc)) from exc
        except PreviewConflictError as exc:
            raise ConflictError(self._preview_conflict_message(exc)) from exc
        except PreviewValidationError as exc:
            raise ValueError(str(exc)) from exc
        return self._build_preview_view(admin_id=admin_id, preview_id=preview_id)

    def commit_document_preview(
        self,
        *,
        admin_id: str,
        preview_id: str,
        content_hash: str,
        chunk_config_hash: str,
        title: str | None = None,
        source_url: str | None = None,
    ) -> UploadedDocumentView:
        try:
            record = self._previews().get_owned_pending(
                preview_id, admin_id=admin_id, for_update=True
            )
        except PreviewNotFoundError as exc:
            raise ResourceNotFoundError(str(exc)) from exc
        except PreviewConflictError as exc:
            raise ConflictError(self._preview_conflict_message(exc)) from exc
        self._require_active_kb(record.knowledge_base_id)
        try:
            uploaded = self._previews().consume(
                preview_id,
                admin_id=admin_id,
                expected_content_hash=content_hash,
                expected_config_hash=chunk_config_hash,
            )
        except PreviewNotFoundError as exc:
            raise ResourceNotFoundError(str(exc)) from exc
        except PreviewConflictError as exc:
            raise ConflictError(self._preview_conflict_message(exc)) from exc

        return self._ingest_uploaded(
            uploaded,
            knowledge_base_id=record.knowledge_base_id,
            config=record.config,
            title=title,
            source_url=source_url,
        )

    def delete_document_preview(self, *, admin_id: str, preview_id: str) -> None:
        try:
            self._previews().delete_owned(preview_id, admin_id=admin_id)
        except PreviewNotFoundError as exc:
            raise ResourceNotFoundError(str(exc)) from exc
        except PreviewConflictError as exc:
            raise ConflictError(self._preview_conflict_message(exc)) from exc

    def _previews(self) -> PreviewService:
        return PreviewService(self._session, settings=self._settings)

    def _require_active_kb(self, knowledge_base_id: str) -> KnowledgeBase:
        kb = self._session.get(KnowledgeBase, knowledge_base_id)
        if kb is None:
            raise ResourceNotFoundError(
                f"knowledge base not found: {knowledge_base_id}"
            )
        if kb.status != "active":
            raise ConflictError(f"knowledge base is not active: {knowledge_base_id}")
        return kb

    def effective_chunk_config(self, knowledge_base_id: str) -> ChunkConfig:
        stored = SqlAlchemyKnowledgeBaseChunkConfigRepository(self._session).get(
            knowledge_base_id
        )
        if stored is not None:
            return stored.config
        return self._settings.chunk_config()

    def _build_preview_view(
        self,
        *,
        admin_id: str,
        preview_id: str,
    ) -> PreviewView:
        # Unchecked expiry: owned expired/consumed/deleted must map to 40902,
        # not hard-delete via get_owned → delete_expired → 404.
        try:
            record = self._previews().get_owned_pending(preview_id, admin_id=admin_id)
            raw = self._previews().read_owned_content(preview_id, admin_id=admin_id)
        except PreviewNotFoundError as exc:
            raise ResourceNotFoundError(str(exc)) from exc
        except PreviewConflictError as exc:
            raise ConflictError(self._preview_conflict_message(exc)) from exc
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("upload is not valid UTF-8") from exc

        stored_title = (
            record.title.strip() if record.title and record.title.strip() else None
        )
        stored_url = (
            record.source_url.strip()
            if record.source_url and record.source_url.strip()
            else None
        )
        # Temporary source for preview parse/chunk only (not persisted).
        temp_external = f"preview/{record.filename}"
        source = SourceDocument(
            source_type="upload",
            external_id=temp_external,
            title=stored_title
            or self._title_from(filename=record.filename, content=decoded),
            source_url=stored_url or f"upload://preview/{record.id}",
            content=decoded,
            source_updated_at=None,
            metadata={"filename": record.filename, "source_type": "upload"},
        )
        warnings: list[str] = []
        try:
            parsed = parse_source(source)
        except EmptyDocumentError as exc:
            raise ValueError(str(exc)) from exc
        except UnsupportedDocumentError as exc:
            raise ValueError(str(exc)) from exc

        chunker = StructureChunker(
            config=record.config, token_counter=default_token_counter()
        )
        drafts = chunker.chunk(parsed)
        for draft in drafts:
            if draft.metadata.get("split") == "true":
                warnings.append(
                    f"chunk {draft.position} was split because it exceeded max_tokens"
                )
        if not drafts:
            warnings.append("preview produced no chunks")

        chunks = tuple(
            PreviewChunkView(
                position=draft.position,
                content=draft.text,
                token_count=draft.token_count,
                heading_path=draft.heading_path,
                structure_type=str(draft.metadata.get("kind", "paragraph")),
            )
            for draft in drafts
        )
        token_count = sum(chunk.token_count for chunk in chunks)
        title = stored_title or parsed.title
        return PreviewView(
            preview_id=record.id,
            expires_at=record.expires_at,
            knowledge_base_id=record.knowledge_base_id,
            filename=record.filename,
            title=title,
            size_bytes=len(raw),
            content_hash=record.content_hash,
            chunk_config=record.config.to_json_dict(),
            chunk_config_hash=record.config_hash,
            chunk_count=len(chunks),
            token_count=token_count,
            warnings=tuple(dict.fromkeys(warnings)),
            chunks=chunks,
        )

    def _ingest_uploaded(
        self,
        uploaded: UploadedSource,
        *,
        knowledge_base_id: str,
        config: ChunkConfig,
        title: str | None,
        source_url: str | None,
    ) -> UploadedDocumentView:
        resolved_title = title.strip() if title and title.strip() else uploaded.title
        if source_url and source_url.strip():
            resolved_url = source_url.strip()
        else:
            resolved_url = uploaded.source_url
        source = SourceDocument(
            source_type="upload",
            external_id=uploaded.external_id,
            title=resolved_title,
            source_url=resolved_url,
            content=uploaded.content,
            source_updated_at=uploaded.source_updated_at,
            metadata=dict(uploaded.metadata),
        )
        try:
            result = DefaultIngestionService.create(
                self._session, chunk_config=config
            ).ingest(source, knowledge_base_id)
        except (EmptyDocumentError, UnsupportedDocumentError, ValueError) as exc:
            raise ValueError(str(exc)) from exc

        SqlAlchemySourceContentRepository(self._session).upsert(
            document_id=result.document_id,
            content=uploaded.content,
            content_hash=uploaded.content_hash,
            encoding="utf-8",
        )
        return UploadedDocumentView(
            document_id=result.document_id,
            revision_id=result.revision_id,
            knowledge_base_id=knowledge_base_id,
            source_type="upload",
            external_id=uploaded.external_id,
            title=resolved_title,
            source_url=resolved_url,
            content_hash=uploaded.content_hash,
            chunk_config_hash=config.stable_hash(),
            chunk_count=result.chunk_count,
            status=result.status,
        )

    @staticmethod
    def _preview_conflict_message(exc: PreviewConflictError) -> str:
        message = str(exc).strip().lower()
        if "expired" in message:
            return "preview expired"
        if "consumed" in message:
            return "preview already consumed"
        if "deleted" in message:
            return "preview deleted"
        if "content hash" in message:
            return "preview content hash mismatch"
        if "config hash" in message:
            return "preview config hash mismatch"
        return str(exc).strip() or "preview unavailable"

    @staticmethod
    def _title_from(*, filename: str, content: str) -> str:
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("# "):
                return stripped.removeprefix("# ").strip()
            if stripped:
                return stripped[:120]
        stem = filename.rsplit(".", 1)[0] if "." in filename else filename
        return stem or filename
