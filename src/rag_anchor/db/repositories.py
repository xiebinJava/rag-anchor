"""Document and revision persistence repository."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.db.models import (
    Chunk,
    Document,
    DocumentRevision,
    DocumentSourceContent,
    IndexVersion,
    KnowledgeBase,
    KnowledgeBaseChunkConfig,
)
from rag_anchor.documents.chunk_config import ChunkConfig, is_chunk_config_replayable

RevisionStatus = Literal["pending", "ready", "active", "failed", "inactive", "purged"]


class StaleIndexSnapshotError(ValueError):
    """Raised when a build tries to publish against a newer active index."""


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
        status=revision.status,  # type: ignore[arg-type]
        source_updated_at=revision.source_updated_at,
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
            select(Document).where(
                Document.knowledge_base_id == knowledge_base_id,
                Document.source_type == source_type,
                Document.external_id == external_id,
            )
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

    def list_snapshot_revisions(
        self, knowledge_base_id: str
    ) -> tuple[RevisionRecord, ...]:
        documents = self._session.scalars(
            select(Document).where(Document.knowledge_base_id == knowledge_base_id)
        ).all()
        selected: list[RevisionRecord] = []
        for document in documents:
            ready = self._session.scalars(
                select(DocumentRevision)
                .where(
                    DocumentRevision.document_id == document.id,
                    DocumentRevision.status == "ready",
                )
                .order_by(DocumentRevision.created_at.desc())
            ).first()
            if ready is not None:
                selected.append(_to_revision_record(ready))
                continue
            if document.active_revision_id is None:
                continue
            active = self._session.get(DocumentRevision, document.active_revision_id)
            if active is not None and active.status == "active":
                selected.append(_to_revision_record(active))
        return tuple(selected)

    def publish_index(
        self,
        knowledge_base_id: str,
        index_version_id: str,
        revision_ids: tuple[str, ...],
        *,
        expected_active_index_version_id: str | None = None,
        require_current: bool = False,
    ) -> None:
        # Lock the pointer row only for the short publish transaction. The
        # expensive embedding build remains outside this critical section.
        knowledge_base = self._session.scalar(
            select(KnowledgeBase)
            .where(KnowledgeBase.id == knowledge_base_id)
            .with_for_update()
        )
        if knowledge_base is None:
            raise ValueError(f"knowledge base not found: {knowledge_base_id}")

        if (
            require_current
            and knowledge_base.active_index_version_id
            != expected_active_index_version_id
        ):
            raise StaleIndexSnapshotError(
                "stale index snapshot: active index changed while building"
            )

        index_version = self._session.get(IndexVersion, index_version_id)
        if index_version is None:
            raise ValueError(f"index version not found: {index_version_id}")
        if index_version.knowledge_base_id != knowledge_base_id:
            raise ValueError("index version does not belong to knowledge base")

        selected = list(
            self._session.scalars(
                select(DocumentRevision).where(DocumentRevision.id.in_(revision_ids))
            ).all()
        )
        if len(selected) != len(set(revision_ids)):
            raise ValueError("one or more revision ids were not found")

        previous_index_id = knowledge_base.active_index_version_id
        document_ids = {revision.document_id for revision in selected}
        for document_id in document_ids:
            document = self._session.get(Document, document_id)
            if document is None:
                continue
            old_revision_id = document.active_revision_id
            new_revision = next(
                revision for revision in selected if revision.document_id == document_id
            )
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
