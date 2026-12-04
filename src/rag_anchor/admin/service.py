"""Admin catalog operations for knowledge bases and documents."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from rag_anchor.api.exceptions import ConflictError, ResourceNotFoundError
from rag_anchor.config import Settings, get_settings
from rag_anchor.db.models import (
    Chunk,
    Document,
    DocumentRevision,
    IndexVersion,
    KnowledgeBase,
    KnowledgeSourceBinding,
)
from rag_anchor.db.repositories import (
    SqlAlchemyKnowledgeBaseChunkConfigRepository,
    SqlAlchemySourceContentRepository,
)
from rag_anchor.documents.chunk_config import (
    ChunkConfig,
    default_token_counter,
    is_chunk_config_replayable,
)
from rag_anchor.documents.chunking import StructureChunker
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.documents.models import SourceDocument
from rag_anchor.documents.parsers import (
    EmptyDocumentError,
    UnsupportedDocumentError,
    parse_source,
)
from rag_anchor.rag.readiness import clear_ready_cache
from rag_anchor.uploads.models import UploadedSource
from rag_anchor.uploads.service import (
    PreviewConflictError,
    PreviewNotFoundError,
    PreviewService,
    PreviewValidationError,
)

logger = logging.getLogger("rag_anchor.admin")


@dataclass(frozen=True, slots=True)
class KnowledgeBaseSummary:
    id: str
    name: str
    status: str
    active_index_version_id: str | None
    document_count: int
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


@dataclass(frozen=True, slots=True)
class ChunkSummary:
    id: str
    revision_id: str
    position: int
    text: str
    token_count: int
    metadata: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RevisionChunksPage:
    revision_id: str
    total: int
    offset: int
    limit: int
    items: tuple[ChunkSummary, ...]


@dataclass(frozen=True, slots=True)
class DocumentDetail:
    document: DocumentSummary
    revisions: tuple[RevisionSummary, ...]
    active_index_version_id: str | None
    active_index_status: str | None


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


class AdminCatalogService:
    """Read and lifecycle operations for the admin control plane."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self._session = session
        self._settings = settings or get_settings()

    def list_knowledge_bases(self) -> list[KnowledgeBaseSummary]:
        rows = self._session.scalars(
            select(KnowledgeBase).order_by(KnowledgeBase.created_at.asc())
        ).all()
        out: list[KnowledgeBaseSummary] = []
        for kb in rows:
            count = int(
                self._session.scalar(
                    select(func.count())
                    .select_from(Document)
                    .where(Document.knowledge_base_id == kb.id)
                )
                or 0
            )
            out.append(
                KnowledgeBaseSummary(
                    id=kb.id,
                    name=kb.name,
                    status=kb.status,
                    active_index_version_id=kb.active_index_version_id,
                    document_count=count,
                    created_at=kb.created_at,
                )
            )
        return out

    def create_knowledge_base(self, *, kb_id: str, name: str) -> KnowledgeBaseSummary:
        cleaned_id = kb_id.strip()
        cleaned_name = name.strip()
        if not cleaned_id or not cleaned_name:
            raise ValueError("id and name must not be empty")
        existing = self._session.get(KnowledgeBase, cleaned_id)
        if existing is not None:
            raise ConflictError(f"knowledge base already exists: {cleaned_id}")
        name_clash = self._session.scalar(
            select(KnowledgeBase).where(KnowledgeBase.name == cleaned_name)
        )
        if name_clash is not None:
            raise ConflictError(f"knowledge base name already exists: {cleaned_name}")
        kb = KnowledgeBase(id=cleaned_id, name=cleaned_name, status="active")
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
            status=kb.status,
            active_index_version_id=kb.active_index_version_id,
            document_count=0,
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
        count = int(
            self._session.scalar(
                select(func.count())
                .select_from(Document)
                .where(Document.knowledge_base_id == kb.id)
            )
            or 0
        )
        return KnowledgeBaseSummary(
            id=kb.id,
            name=kb.name,
            status=kb.status,
            active_index_version_id=kb.active_index_version_id,
            document_count=count,
            created_at=kb.created_at,
        )

    _DOCUMENT_STATUSES = frozenset(
        {"", "pending", "ready", "active", "failed", "inactive", "purged"}
    )

    def get_knowledge_base(self, kb_id: str) -> KnowledgeBaseSummary:
        kb = self._session.get(KnowledgeBase, kb_id)
        if kb is None:
            raise ResourceNotFoundError(f"knowledge base not found: {kb_id}")
        count = int(
            self._session.scalar(
                select(func.count())
                .select_from(Document)
                .where(Document.knowledge_base_id == kb.id)
            )
            or 0
        )
        return KnowledgeBaseSummary(
            id=kb.id,
            name=kb.name,
            status=kb.status,
            active_index_version_id=kb.active_index_version_id,
            document_count=count,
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

        docs = self._session.scalars(
            select(Document)
            .where(Document.knowledge_base_id == kb_id)
            .order_by(Document.updated_at.desc(), Document.id.desc())
        ).all()

        filtered: list[DocumentSummary] = []
        for doc in docs:
            soft = self._is_soft_deleted(doc)
            if soft and not include_soft_deleted:
                continue
            summary = self._document_summary(doc)
            if query is not None and query.strip():
                needle = query.strip().lower()
                if needle not in summary.title.lower():
                    continue
            if status is not None:
                # status="" → no active revision (active_revision_status is None)
                if status == "":
                    if summary.active_revision_status is not None:
                        continue
                elif summary.active_revision_status != status:
                    continue
            filtered.append(summary)

        total = len(filtered)
        page_items = tuple(filtered[offset : offset + limit])
        return DocumentListPage(
            total=total, offset=offset, limit=limit, items=page_items
        )

    def _is_soft_deleted(self, document: Document) -> bool:
        """Soft-deleted: no active pointer and every revision is purged."""

        if document.active_revision_id is not None:
            return False
        revisions = self._session.scalars(
            select(DocumentRevision).where(DocumentRevision.document_id == document.id)
        ).all()
        if not revisions:
            return False
        return all(revision.status == "purged" for revision in revisions)

    def get_document(self, document_id: str) -> DocumentDetail:
        document = self._session.scalar(
            select(Document)
            .where(Document.id == document_id)
            .options(
                selectinload(Document.revisions).selectinload(DocumentRevision.chunks)
            )
        )
        if document is None:
            raise ResourceNotFoundError(f"document not found: {document_id}")
        kb = self._session.get(KnowledgeBase, document.knowledge_base_id)
        index_status: str | None = None
        index_id = kb.active_index_version_id if kb is not None else None
        if index_id is not None:
            index = self._session.get(IndexVersion, index_id)
            index_status = index.status if index is not None else None
        revisions = tuple(
            RevisionSummary(
                id=rev.id,
                status=rev.status,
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
            )
            for rev in sorted(document.revisions, key=lambda item: item.created_at)
        )
        return DocumentDetail(
            document=self._document_summary(document),
            revisions=revisions,
            active_index_version_id=index_id,
            active_index_status=index_status,
        )

    def deactivate_document(self, document_id: str) -> DocumentSummary:
        document = self._session.get(Document, document_id)
        if document is None:
            raise ResourceNotFoundError(f"document not found: {document_id}")
        revision_id = document.active_revision_id
        if revision_id is not None:
            revision = self._session.get(DocumentRevision, revision_id)
            if revision is not None and revision.status == "active":
                revision.status = "inactive"
            document.active_revision_id = None
            self._session.flush()
            logger.info(
                "admin_document_deactivated",
                extra={"resource_type": "document", "resource_id": document.id},
            )
        return self._document_summary(document)

    def soft_delete_document(self, document_id: str) -> DocumentSummary:
        document = self._session.get(Document, document_id)
        if document is None:
            raise ResourceNotFoundError(f"document not found: {document_id}")
        revisions = self._session.scalars(
            select(DocumentRevision).where(DocumentRevision.document_id == document_id)
        ).all()
        for revision in revisions:
            if revision.status != "purged":
                revision.status = "purged"
        document.active_revision_id = None
        self._session.flush()
        logger.info(
            "admin_document_soft_deleted",
            extra={"resource_type": "document", "resource_id": document.id},
        )
        return self._document_summary(document)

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
        """Replace active bindings for a KB (PUT semantics; soft-deletes prior rows)."""

        kb = self._session.get(KnowledgeBase, kb_id)
        if kb is None:
            raise ResourceNotFoundError(f"knowledge base not found: {kb_id}")
        # Soft-delete so historical sync_runs.binding_id FKs remain valid.
        now = datetime.now(UTC)
        existing = self._session.scalars(
            select(KnowledgeSourceBinding).where(
                KnowledgeSourceBinding.knowledge_base_id == kb_id,
                KnowledgeSourceBinding.deleted_at.is_(None),
            )
        ).all()
        for row in existing:
            row.deleted_at = now
            row.enabled = False
        self._session.flush()
        created: list[KnowledgeSourceBinding] = []
        for source_type, space_id, root_id, enabled in bindings:
            cleaned_type = source_type.strip()
            cleaned_space = space_id.strip()
            if not cleaned_type or not cleaned_space:
                raise ValueError("source_type and source_space_id are required")
            row = KnowledgeSourceBinding(
                id=str(uuid4()),
                knowledge_base_id=kb_id,
                source_type=cleaned_type,
                source_space_id=cleaned_space,
                source_root_id=(root_id.strip() if root_id else None),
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

    def _document_summary(self, document: Document) -> DocumentSummary:
        status: str | None = None
        if document.active_revision_id is not None:
            revision = self._session.get(DocumentRevision, document.active_revision_id)
            status = revision.status if revision is not None else None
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
            record = self._previews().get_owned_pending(preview_id, admin_id=admin_id)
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
