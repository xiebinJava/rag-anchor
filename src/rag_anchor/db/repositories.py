"""Document and revision persistence repository."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

from sqlalchemy import ARRAY, Select, String, exists, func, or_, select, update
from sqlalchemy.orm import Session, aliased, joinedload

from rag_anchor.db.models import (
    REPLACEMENT_READY,
    Chunk,
    CloudDocumentSource,
    Document,
    DocumentRetirement,
    DocumentRevision,
    DocumentRevisionInput,
    DocumentSourceContent,
    IndexVersion,
    KnowledgeBase,
    KnowledgeBaseChunkConfig,
    KnowledgeSourceBinding,
)
from rag_anchor.documents.chunk_config import ChunkConfig, is_chunk_config_replayable
from rag_anchor.sources.cloud_docs import CLOUD_SOURCE_TYPE


def lock_knowledge_base(session: Session, kb_id: str) -> KnowledgeBase | None:
    # Serialize lifecycle writes without blocking foreign-key references to the KB.
    return session.get(
        KnowledgeBase,
        kb_id,
        with_for_update={"key_share": True},
        populate_existing=True,
    )


def mark_ready_revisions_failed(session: Session, revision_ids: Sequence[str]) -> None:
    if revision_ids:
        session.execute(
            update(DocumentRevision)
            .where(
                DocumentRevision.id.in_(revision_ids),
                DocumentRevision.status == "ready",
                DocumentRevision.reparse_id.is_(None),
            )
            .values(status="failed")
        )


def approved_cloud_revision(
    session: Session, revision_id: str, approval_key: str
) -> int | None:
    return session.scalar(
        select(DocumentRevisionInput.cloud_source_revision).where(
            DocumentRevisionInput.revision_id == revision_id,
            DocumentRevisionInput.cloud_approval_key == approval_key,
        )
    )


RevisionStatus = Literal["pending", "ready", "active", "failed", "inactive", "purged"]


class StaleIndexSnapshotError(ValueError):
    """Raised when the index or the selected revisions changed during a build."""


class IndexVersionChangedError(StaleIndexSnapshotError):
    """The active index advanced while a build was in progress."""


@dataclass(frozen=True, slots=True)
class DocumentRecord:
    """Application-facing document identity and active pointer."""

    id: str
    knowledge_base_id: str
    source_type: str
    external_id: str
    title: str
    source_url: str
    active_revision_id: str | None


@dataclass(frozen=True, slots=True)
class RevisionRecord:
    """Application-facing document revision."""

    id: str
    document_id: str
    content_hash: str
    chunk_config_hash: str
    status: RevisionStatus
    source_updated_at: datetime | None = None
    chunk_config_json: dict[str, object] | None = None
    reparse_id: str | None = None

    @property
    def config_replayable(self) -> bool:
        """True only when complete JSON rebuilds to the stored config hash."""

        return is_chunk_config_replayable(
            self.chunk_config_json, self.chunk_config_hash
        )


@dataclass(frozen=True, slots=True)
class ChunkRecord:
    """Application-facing chunk belonging to a revision."""

    id: str
    revision_id: str
    position: int
    text: str
    token_count: int
    metadata: dict[str, object]


class DocumentRepository(Protocol):
    """Persistence boundary for documents, revisions, and index publish."""

    def upsert_document(self, document: DocumentRecord) -> DocumentRecord: ...

    def get_document_by_identity(
        self,
        knowledge_base_id: str,
        source_type: str,
        external_id: str,
    ) -> DocumentRecord | None: ...

    def create_revision(self, revision: RevisionRecord) -> RevisionRecord: ...

    def find_revision_by_build_identity(
        self,
        document_id: str,
        content_hash: str,
        chunk_config_hash: str,
    ) -> RevisionRecord | None: ...

    def set_revision_status(
        self, revision_id: str, status: RevisionStatus
    ) -> RevisionRecord: ...

    def replace_chunks(
        self, revision_id: str, chunks: tuple[ChunkRecord, ...]
    ) -> tuple[ChunkRecord, ...]: ...

    def list_chunks(self, revision_id: str) -> tuple[ChunkRecord, ...]: ...

    def get_active_revision(self, document_id: str) -> RevisionRecord | None: ...

    def list_snapshot_revisions(
        self, knowledge_base_id: str
    ) -> tuple[RevisionRecord, ...]: ...

    def publish_index(
        self,
        knowledge_base_id: str,
        index_version_id: str,
        revision_ids: tuple[str, ...],
        *,
        expected_active_index_version_id: str | None = None,
        require_current: bool = False,
    ) -> None: ...


def _to_document_record(document: Document) -> DocumentRecord:
    return DocumentRecord(
        id=document.id,
        knowledge_base_id=document.knowledge_base_id,
        source_type=document.source_type,
        external_id=document.external_id,
        title=document.title,
        source_url=document.source_url,
        active_revision_id=document.active_revision_id,
    )


def _to_revision_record(revision: DocumentRevision) -> RevisionRecord:
    return RevisionRecord(
        id=revision.id,
        document_id=revision.document_id,
        content_hash=revision.content_hash,
        chunk_config_hash=revision.chunk_config_hash,
        status="ready" if revision.status == REPLACEMENT_READY else revision.status,  # type: ignore[arg-type]
        source_updated_at=revision.source_updated_at,
        reparse_id=revision.reparse_id,
        chunk_config_json=(
            dict(revision.chunk_config_json)
            if revision.chunk_config_json is not None
            else None
        ),
    )


def _to_chunk_record(chunk: Chunk) -> ChunkRecord:
    return ChunkRecord(
        id=chunk.id,
        revision_id=chunk.revision_id,
        position=chunk.position,
        text=chunk.text,
        token_count=chunk.token_count,
        metadata=dict(chunk.metadata_json or {}),
    )


@dataclass(frozen=True, slots=True)
class DocumentPublication:
    document: Document
    ready_revision_id: str | None
    knowledge_base: KnowledgeBase | None
    index_status: str | None
    retired: bool
    searchable_pdf_revisions: frozenset[str]


class SqlAlchemyDocumentRepository:
    """SQLAlchemy implementation of DocumentRepository."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def upsert_document(self, document: DocumentRecord) -> DocumentRecord:
        existing = self._session.scalar(
            select(Document).where(
                Document.knowledge_base_id == document.knowledge_base_id,
                Document.source_type == document.source_type,
                Document.external_id == document.external_id,
            )
        )
        if existing is None:
            row = Document(
                id=document.id,
                knowledge_base_id=document.knowledge_base_id,
                source_type=document.source_type,
                external_id=document.external_id,
                title=document.title,
                source_url=document.source_url,
                active_revision_id=document.active_revision_id,
            )
            self._session.add(row)
            self._session.flush()
            return _to_document_record(row)

        existing.title = document.title
        existing.source_url = document.source_url
        if document.active_revision_id is not None:
            existing.active_revision_id = document.active_revision_id
        self._session.flush()
        return _to_document_record(existing)

    def get_document_by_identity(
        self,
        knowledge_base_id: str,
        source_type: str,
        external_id: str,
    ) -> DocumentRecord | None:
        existing = self._session.scalar(
            select(Document)
            .where(
                Document.knowledge_base_id == knowledge_base_id,
                Document.source_type == source_type,
                Document.external_id == external_id,
            )
            .execution_options(populate_existing=True)
        )
        if existing is None:
            return None
        return _to_document_record(existing)

    def create_revision(self, revision: RevisionRecord) -> RevisionRecord:
        row = DocumentRevision(
            id=revision.id,
            document_id=revision.document_id,
            content_hash=revision.content_hash,
            chunk_config_hash=revision.chunk_config_hash,
            chunk_config_json=(
                dict(revision.chunk_config_json)
                if revision.chunk_config_json is not None
                else None
            ),
            status=revision.status,
            staged_at=datetime.now(UTC) if revision.status == "ready" else None,
            source_updated_at=revision.source_updated_at,
        )
        self._session.add(row)
        self._session.flush()
        return _to_revision_record(row)

    def find_revision_by_build_identity(
        self,
        document_id: str,
        content_hash: str,
        chunk_config_hash: str,
    ) -> RevisionRecord | None:
        revision = self._session.scalars(
            select(DocumentRevision)
            .where(
                DocumentRevision.document_id == document_id,
                DocumentRevision.content_hash == content_hash,
                DocumentRevision.chunk_config_hash == chunk_config_hash,
            )
            .order_by(DocumentRevision.created_at.desc())
        ).first()
        if revision is None:
            return None
        return _to_revision_record(revision)

    def set_revision_status(
        self, revision_id: str, status: RevisionStatus
    ) -> RevisionRecord:
        revision = self._session.get(DocumentRevision, revision_id)
        if revision is None:
            raise ValueError(f"revision not found: {revision_id}")
        revision.status = status
        if status == "ready":
            revision.staged_at = datetime.now(UTC)
        self._session.flush()
        return _to_revision_record(revision)

    def replace_chunks(
        self, revision_id: str, chunks: tuple[ChunkRecord, ...]
    ) -> tuple[ChunkRecord, ...]:
        existing = self._session.scalars(
            select(Chunk).where(Chunk.revision_id == revision_id)
        ).all()
        for row in existing:
            self._session.delete(row)
        self._session.flush()

        created: list[ChunkRecord] = []
        for chunk in chunks:
            row = Chunk(
                id=chunk.id,
                revision_id=revision_id,
                position=chunk.position,
                text=chunk.text,
                token_count=chunk.token_count,
                metadata_json=dict(chunk.metadata),
            )
            self._session.add(row)
            created.append(chunk)
        self._session.flush()
        return tuple(created)

    def list_chunks(self, revision_id: str) -> tuple[ChunkRecord, ...]:
        rows = self._session.scalars(
            select(Chunk)
            .where(Chunk.revision_id == revision_id)
            .order_by(Chunk.position.asc())
        ).all()
        return tuple(_to_chunk_record(row) for row in rows)

    def get_active_revision(self, document_id: str) -> RevisionRecord | None:
        document = self._session.get(Document, document_id)
        if document is None or document.active_revision_id is None:
            return None
        revision = self._session.get(DocumentRevision, document.active_revision_id)
        if revision is None:
            return None
        return _to_revision_record(revision)

    def get_reparse_candidate(
        self, knowledge_base_id: str, reparse_id: str
    ) -> DocumentRevision | None:
        active = aliased(DocumentRevision)
        return self._session.scalar(
            select(DocumentRevision)
            .join(Document, Document.id == DocumentRevision.document_id)
            .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
            .join(active, active.id == Document.active_revision_id)
            .where(
                Document.knowledge_base_id == knowledge_base_id,
                KnowledgeBase.status == "active",
                DocumentRevision.reparse_id == reparse_id,
                DocumentRevision.status == "ready",
                active.document_id == Document.id,
                active.status == "active",
                active.content_hash == DocumentRevision.content_hash,
                ~exists().where(DocumentRetirement.document_id == Document.id),
            )
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def _ready_revisions(
        *, include_replacements: bool = True
    ) -> Select[DocumentRevision]:
        active = aliased(DocumentRevision)
        staged_at = func.coalesce(
            DocumentRevision.staged_at, DocumentRevision.created_at
        )
        eligible_status = (
            DocumentRevision.status == "ready"
        ) & DocumentRevision.replacement_base_revision_id.is_(None)
        if include_replacements:
            eligible_status = or_(
                eligible_status,
                (DocumentRevision.status == REPLACEMENT_READY)
                & (active.status == "active")
                & (DocumentRevision.replacement_base_revision_id == active.id),
            )
        return (
            select(DocumentRevision)
            .join(Document, Document.id == DocumentRevision.document_id)
            .outerjoin(active, active.id == Document.active_revision_id)
            .where(
                eligible_status,
                DocumentRevision.reparse_id.is_(None),
                or_(
                    active.id.is_(None),
                    staged_at > func.coalesce(active.staged_at, active.created_at),
                ),
            )
            .order_by(
                DocumentRevision.document_id,
                staged_at.desc(),
                DocumentRevision.id.desc(),
            )
        )

    def get_ready_document_revision(
        self, document_id: str, *, include_replacements: bool = True
    ) -> DocumentRevision | None:
        return self._session.scalar(
            self._ready_revisions(include_replacements=include_replacements)
            .where(DocumentRevision.document_id == document_id)
            .limit(1)
        )

    @staticmethod
    def searchable_pdf_inputs(
        document_id: str,
    ) -> Select[DocumentRevisionInput]:
        return (
            select(DocumentRevisionInput)
            .join(
                DocumentRevision,
                DocumentRevisionInput.revision_id == DocumentRevision.id,
            )
            .join(Document, DocumentRevision.document_id == Document.id)
            .join(KnowledgeBase, Document.knowledge_base_id == KnowledgeBase.id)
            .outerjoin(
                DocumentRetirement, DocumentRetirement.document_id == Document.id
            )
            .where(
                Document.id == document_id,
                Document.source_type == "upload",
                KnowledgeBase.status == "active",
                DocumentRetirement.document_id.is_(None),
                DocumentRevision.status.in_(
                    ("ready", REPLACEMENT_READY, "active", "inactive", "failed")
                ),
                DocumentRevisionInput.searchable_pdf_sha256.is_not(None),
            )
        )

    def get_document_publication(self, document_id: str) -> DocumentPublication | None:
        # Read the index and revision pointers in one database snapshot.
        ready_id = (
            self._ready_revisions()
            .where(DocumentRevision.document_id == document_id)
            .with_only_columns(DocumentRevision.id)
            .limit(1)
            .correlate(None)
            .scalar_subquery()
        )
        retired = exists().where(DocumentRetirement.document_id == Document.id)
        pdf_revisions = (
            self.searchable_pdf_inputs(document_id)
            .with_only_columns(
                func.array_agg(
                    DocumentRevisionInput.revision_id,
                    type_=ARRAY(String(), as_tuple=True),
                )
            )
            .correlate(None)
            .scalar_subquery()
        )
        row = (
            self._session.execute(
                select(
                    Document,
                    ready_id,
                    KnowledgeBase,
                    IndexVersion.status,
                    retired,
                    pdf_revisions,
                )
                .outerjoin(
                    KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id
                )
                .outerjoin(
                    IndexVersion,
                    IndexVersion.id == KnowledgeBase.active_index_version_id,
                )
                .where(Document.id == document_id)
                .options(
                    joinedload(Document.revisions).selectinload(DocumentRevision.chunks)
                )
            )
            .unique()
            .one_or_none()
        )
        if row is None:
            return None
        document, ready_revision_id, kb, index_status, is_retired, pdf_ids = row
        return DocumentPublication(
            document,
            ready_revision_id,
            kb,
            index_status,
            is_retired,
            frozenset(pdf_ids or ()),
        )

    def list_ready_revision_ids(self, knowledge_base_id: str) -> dict[str, str]:
        rows = self._session.execute(
            self._ready_revisions()
            .with_only_columns(DocumentRevision.document_id, DocumentRevision.id)
            .where(
                Document.knowledge_base_id == knowledge_base_id,
                ~exists().where(DocumentRetirement.document_id == Document.id),
            )
        )
        latest: dict[str, str] = {}
        for document_id, revision_id in rows:
            latest.setdefault(document_id, revision_id)
        return latest

    def get_publishable_document_revision(
        self,
        document: Document,
        *,
        include_ready: bool = True,
        include_replacements: bool = True,
    ) -> DocumentRevision | None:
        if include_ready:
            ready = self.get_ready_document_revision(
                document.id, include_replacements=include_replacements
            )
            if ready is not None:
                return ready
        if document.active_revision_id is None:
            return None
        active = self._session.get(DocumentRevision, document.active_revision_id)
        if active is not None and active.status == "active":
            return active
        return None

    def list_snapshot_revisions(
        self,
        knowledge_base_id: str,
        *,
        reparse_id: str | None = None,
        document_id: str | None = None,
        active_only: bool = False,
        sync_candidate_id: str | None = None,
    ) -> tuple[RevisionRecord, ...]:
        candidate = None
        if reparse_id is not None:
            candidate = self.get_reparse_candidate(knowledge_base_id, reparse_id)
            if candidate is None:
                raise StaleIndexSnapshotError(
                    "reparse candidate is no longer available"
                )

        if sync_candidate_id is not None:
            candidate = self._session.get(
                DocumentRevision, sync_candidate_id, populate_existing=True
            )
            if candidate is None or candidate.status != "cloud_sync_ready":
                raise StaleIndexSnapshotError(
                    "cloud sync candidate is no longer available"
                )
        documents = self._session.scalars(
            select(Document).where(
                Document.knowledge_base_id == knowledge_base_id,
                ~exists().where(DocumentRetirement.document_id == Document.id),
            )
        ).all()
        selected: list[RevisionRecord] = []
        for document in documents:
            if candidate is not None and candidate.document_id == document.id:
                selected.append(_to_revision_record(candidate))
                continue
            revision = self.get_publishable_document_revision(
                document,
                include_ready=not active_only and document_id in (None, document.id),
                include_replacements=document_id == document.id,
            )
            if revision is not None:
                selected.append(_to_revision_record(revision))
        if candidate is not None and not any(
            item.id == candidate.id for item in selected
        ):
            raise StaleIndexSnapshotError("reparse candidate is no longer available")
        if document_id is not None and not any(
            item.document_id == document_id for item in selected
        ):
            raise StaleIndexSnapshotError("document has no publishable revision")
        return tuple(selected)

    def publish_index(
        self,
        knowledge_base_id: str,
        index_version_id: str,
        revision_ids: tuple[str, ...],
        *,
        expected_active_index_version_id: str | None = None,
        require_current: bool = False,
        cloud_proofs: dict[str, tuple[int, str]] | None = None,
        reparse_id: str | None = None,
        document_id: str | None = None,
    ) -> None:
        # Lock the pointer row only for the short publish transaction. The
        # expensive embedding build remains outside this critical section.
        knowledge_base = lock_knowledge_base(self._session, knowledge_base_id)
        if knowledge_base is None:
            raise ValueError(f"knowledge base not found: {knowledge_base_id}")

        if (
            require_current
            and knowledge_base.active_index_version_id
            != expected_active_index_version_id
        ):
            raise IndexVersionChangedError(
                "stale index snapshot: active index changed while building"
            )

        if reparse_id is not None:
            candidate = self.get_reparse_candidate(knowledge_base_id, reparse_id)
            if candidate is None or candidate.id not in revision_ids:
                raise StaleIndexSnapshotError(
                    "reparse candidate is no longer available"
                )

        index_version = self._session.get(IndexVersion, index_version_id)
        if index_version is None:
            raise ValueError(f"index version not found: {index_version_id}")
        if index_version.knowledge_base_id != knowledge_base_id:
            raise ValueError("index version does not belong to knowledge base")

        selected = list(
            self._session.scalars(
                select(DocumentRevision)
                .where(DocumentRevision.id.in_(revision_ids))
                .execution_options(populate_existing=True)
            ).all()
        )
        if len(selected) != len(set(revision_ids)):
            raise ValueError("one or more revision ids were not found")

        if len({revision.document_id for revision in selected}) != len(selected):
            raise ValueError("index snapshot has multiple revisions for one document")

        if (
            selected
            and self._session.scalar(
                select(DocumentRetirement.document_id)
                .where(
                    DocumentRetirement.document_id.in_(
                        revision.document_id for revision in selected
                    )
                )
                .limit(1)
            )
            is not None
        ):
            raise StaleIndexSnapshotError(
                "stale index snapshot: a selected document was retired"
            )

        validated: list[tuple[Document, DocumentRevision]] = []
        for new_revision in selected:
            document = self._session.get(
                Document, new_revision.document_id, populate_existing=True
            )
            if document is None or document.knowledge_base_id != knowledge_base_id:
                raise ValueError("selected revision does not belong to knowledge base")
            if new_revision.status not in ("ready", "active", REPLACEMENT_READY) or (
                new_revision.status == "active"
                and document.active_revision_id != new_revision.id
            ):
                raise StaleIndexSnapshotError(
                    "stale index snapshot: a selected revision changed while building"
                )
            if (
                new_revision.status == "ready"
                and new_revision.reparse_id is not None
                and new_revision.reparse_id != reparse_id
            ):
                raise StaleIndexSnapshotError(
                    "reparse candidate requires explicit publication"
                )
            if (
                new_revision.status in ("ready", REPLACEMENT_READY)
                and new_revision.reparse_id is None
            ):
                latest = self.get_ready_document_revision(
                    document.id, include_replacements=document_id == document.id
                )
                if latest is None or latest.id != new_revision.id:
                    raise StaleIndexSnapshotError("document revision changed")
            if document.source_type == CLOUD_SOURCE_TYPE:
                proof = (cloud_proofs or {}).get(new_revision.id)
                source = self._session.get(
                    CloudDocumentSource, document.id, populate_existing=True
                )
                binding = (
                    self._session.get(
                        KnowledgeSourceBinding,
                        source.binding_id,
                        populate_existing=True,
                    )
                    if source
                    else None
                )
                if (
                    source is None
                    or not source.allowed
                    or proof != (source.generation, source.approval_key)
                    or binding is None
                    or not binding.enabled
                    or binding.deleted_at is not None
                    or binding.knowledge_base_id != knowledge_base_id
                    or approved_cloud_revision(
                        self._session, new_revision.id, source.approval_key
                    )
                    is None
                ):
                    raise StaleIndexSnapshotError(
                        "stale cloud document access during index publication"
                    )
            validated.append((document, new_revision))

        previous_index_id = knowledge_base.active_index_version_id
        for document, new_revision in validated:
            if (
                new_revision.status in ("ready", REPLACEMENT_READY)
                and new_revision.reparse_id is None
            ):
                self._session.execute(
                    update(DocumentRevision)
                    .where(
                        DocumentRevision.document_id == document.id,
                        DocumentRevision.id != new_revision.id,
                        DocumentRevision.status == "ready",
                        DocumentRevision.reparse_id.is_(None),
                    )
                    .values(status="inactive")
                )
            old_revision_id = document.active_revision_id
            if old_revision_id is not None and old_revision_id != new_revision.id:
                old_revision = self._session.get(DocumentRevision, old_revision_id)
                if old_revision is not None and old_revision.status == "active":
                    old_revision.status = "inactive"
            new_revision.status = "active"
            document.active_revision_id = new_revision.id

        if previous_index_id is not None and previous_index_id != index_version_id:
            previous = self._session.get(IndexVersion, previous_index_id)
            if previous is not None and previous.status == "active":
                previous.status = "inactive"

        index_version.status = "active"
        knowledge_base.active_index_version_id = index_version_id
        self._session.flush()


@dataclass(frozen=True, slots=True)
class SourceContentRecord:
    """Persisted parser input for a document."""

    document_id: str
    content: str
    content_hash: str
    encoding: str


@dataclass(frozen=True, slots=True)
class KnowledgeBaseChunkConfigRecord:
    """Persisted default ChunkConfig for a knowledge base."""

    knowledge_base_id: str
    config: ChunkConfig
    config_hash: str
    updated_by: str
    updated_at: datetime | None = None


class SqlAlchemySourceContentRepository:
    """Persist and load exact parser input by document id."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def upsert(
        self,
        *,
        document_id: str,
        content: str,
        content_hash: str,
        encoding: str = "utf-8",
    ) -> SourceContentRecord:
        existing = self._session.get(DocumentSourceContent, document_id)
        if existing is None:
            row = DocumentSourceContent(
                document_id=document_id,
                content=content,
                content_hash=content_hash,
                encoding=encoding,
            )
            self._session.add(row)
        else:
            existing.content = content
            existing.content_hash = content_hash
            existing.encoding = encoding
            row = existing
        self._session.flush()
        return SourceContentRecord(
            document_id=row.document_id,
            content=row.content,
            content_hash=row.content_hash,
            encoding=row.encoding,
        )

    def get(self, document_id: str) -> SourceContentRecord | None:
        row = self._session.get(DocumentSourceContent, document_id)
        if row is None:
            return None
        return SourceContentRecord(
            document_id=row.document_id,
            content=row.content,
            content_hash=row.content_hash,
            encoding=row.encoding,
        )


class SqlAlchemyKnowledgeBaseChunkConfigRepository:
    """Persist per-knowledge-base default ChunkConfig values."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def upsert(
        self,
        *,
        knowledge_base_id: str,
        config: ChunkConfig,
        updated_by: str,
    ) -> KnowledgeBaseChunkConfigRecord:
        payload = config.to_json_dict()
        config_hash = config.stable_hash()
        existing = self._session.get(KnowledgeBaseChunkConfig, knowledge_base_id)
        if existing is None:
            row = KnowledgeBaseChunkConfig(
                knowledge_base_id=knowledge_base_id,
                config_json=payload,
                config_hash=config_hash,
                updated_by=updated_by,
            )
            self._session.add(row)
        else:
            existing.config_json = payload
            existing.config_hash = config_hash
            existing.updated_by = updated_by
            row = existing
        self._session.flush()
        return KnowledgeBaseChunkConfigRecord(
            knowledge_base_id=row.knowledge_base_id,
            config=config,
            config_hash=row.config_hash,
            updated_by=row.updated_by,
            updated_at=row.updated_at,
        )

    def get(self, knowledge_base_id: str) -> KnowledgeBaseChunkConfigRecord | None:
        row = self._session.get(KnowledgeBaseChunkConfig, knowledge_base_id)
        if row is None:
            return None
        from rag_anchor.documents.chunk_config import chunk_config_from_json

        config = chunk_config_from_json(dict(row.config_json))
        return KnowledgeBaseChunkConfigRecord(
            knowledge_base_id=row.knowledge_base_id,
            config=config,
            config_hash=row.config_hash,
            updated_by=row.updated_by,
            updated_at=row.updated_at,
        )
