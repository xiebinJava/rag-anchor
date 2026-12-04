"""SQLAlchemy ORM models for the M1 RAG persistence layer."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Declarative base with stable constraint naming."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


_SEARCHABLE_PDF_PAIR = (
    "(searchable_pdf_bytes IS NULL AND searchable_pdf_sha256 IS NULL) OR "
    "(file_format = 'pdf' AND searchable_pdf_bytes IS NOT NULL "
    "AND searchable_pdf_sha256 IS NOT NULL "
    "AND octet_length(searchable_pdf_bytes) BETWEEN 5 AND 20971520 "
    "AND searchable_pdf_sha256 ~ '^[a-f0-9]{64}$')"
)


class KnowledgeBase(Base):
    """A named knowledge space with an optional active index version."""

    __tablename__ = "knowledge_bases"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    description: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    active_index_version_id: Mapped[str | None] = mapped_column(
        String(128),
        ForeignKey(
            "index_versions.id",
            use_alter=True,
            name="fk_knowledge_bases_active_index_version_id",
        ),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    documents: Mapped[list[Document]] = relationship(back_populates="knowledge_base")
    index_versions: Mapped[list[IndexVersion]] = relationship(
        back_populates="knowledge_base",
        foreign_keys="IndexVersion.knowledge_base_id",
    )


class Document(Base):
    """A source document identity within a knowledge base.

    Identity is ``(knowledge_base_id, source_type, external_id)``. Binding
    replace soft-deletes rows, so ``binding_id`` is not part of the key; sync
    enforces that external ids stay unique per source_type across bindings.
    """

    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint(
            "knowledge_base_id",
            "source_type",
            "external_id",
            name="uq_documents_kb_source_external",
        ),
        Index("ix_documents_tags", "tags", postgresql_using="gin"),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    knowledge_base_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("knowledge_bases.id"),
        nullable=False,
        index=True,
    )
    source_type: Mapped[str] = mapped_column(String(64), nullable=False)
    external_id: Mapped[str] = mapped_column(String(512), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(Text()), nullable=False, default=list, server_default="{}"
    )
    active_revision_id: Mapped[str | None] = mapped_column(
        String(128),
        ForeignKey(
            "document_revisions.id",
            use_alter=True,
            name="fk_documents_active_revision_id",
        ),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    knowledge_base: Mapped[KnowledgeBase] = relationship(back_populates="documents")
    revisions: Mapped[list[DocumentRevision]] = relationship(
        back_populates="document",
        foreign_keys="DocumentRevision.document_id",
    )


class DocumentRetirement(Base):
    """Fence automatic staging and publication for a retired document identity."""

    __tablename__ = "document_retirements"

    document_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    retired_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


REPLACEMENT_READY = "replacement_ready"


class DocumentRevision(Base):
    """An immutable content revision of a document."""

    __tablename__ = "document_revisions"
    __table_args__ = (
        UniqueConstraint("reparse_id", name="uq_document_revisions_reparse_id"),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    document_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("documents.id"),
        nullable=False,
        index=True,
    )
    content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    chunk_config_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    chunk_config_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    reparse_id: Mapped[str | None] = mapped_column(String(36))
    staged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    replacement_base_revision_id: Mapped[str | None] = mapped_column(String(128))
    source_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    document: Mapped[Document] = relationship(
        back_populates="revisions",
        foreign_keys=[document_id],
    )
    chunks: Mapped[list[Chunk]] = relationship(back_populates="revision")


class Chunk(Base):
    """A retrievable text unit belonging to a document revision."""

    __tablename__ = "chunks"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    revision_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("document_revisions.id"),
        nullable=False,
        index=True,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    token_count: Mapped[int] = mapped_column(Integer, nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        default=dict,
        server_default="{}",
    )

    revision: Mapped[DocumentRevision] = relationship(back_populates="chunks")
    embeddings: Mapped[list[ChunkEmbedding]] = relationship(back_populates="chunk")


class IndexVersion(Base):
    """A knowledge-base-wide embedding snapshot."""

    __tablename__ = "index_versions"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    knowledge_base_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("knowledge_bases.id"),
        nullable=False,
        index=True,
    )
    embedding_evidence: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    embedding_provider_fingerprint: Mapped[str | None] = mapped_column(String(64))
    embedding_version: Mapped[str] = mapped_column(String(128), nullable=False)
    model_key: Mapped[str] = mapped_column(String(128), nullable=False)
    chunk_config_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="building")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    knowledge_base: Mapped[KnowledgeBase] = relationship(
        back_populates="index_versions",
        foreign_keys=[knowledge_base_id],
    )
    embeddings: Mapped[list[ChunkEmbedding]] = relationship(
        back_populates="index_version"
    )


class ChunkEmbedding(Base):
    """A vector embedding for a chunk inside an index version."""

    __tablename__ = "chunk_embeddings"
    __table_args__ = (
        UniqueConstraint(
            "index_version_id",
            "chunk_id",
            name="uq_chunk_embeddings_index_chunk",
        ),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    chunk_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("chunks.id"),
        nullable=False,
        index=True,
    )
    index_version_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("index_versions.id"),
        nullable=False,
        index=True,
    )
    embedding_version: Mapped[str] = mapped_column(String(128), nullable=False)
    model_key: Mapped[str] = mapped_column(String(128), nullable=False)
    dimensions: Mapped[int] = mapped_column(Integer, nullable=False)
    vector: Mapped[list[float]] = mapped_column(Vector, nullable=False)

    chunk: Mapped[Chunk] = relationship(back_populates="embeddings")
    index_version: Mapped[IndexVersion] = relationship(back_populates="embeddings")


class Admin(Base):
    """Local control-plane administrator (password hash only)."""

    __tablename__ = "admins"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    username: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    tokens: Mapped[list[AdminToken]] = relationship(back_populates="admin")


class AdminToken(Base):
    """Opaque bearer token; only the hash is stored."""

    __tablename__ = "admin_tokens"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    admin_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("admins.id"),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    admin: Mapped[Admin] = relationship(back_populates="tokens")


class Job(Base):
    """Background control-plane job claimed by a Postgres-backed worker."""

    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    knowledge_base_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("knowledge_bases.id"),
        nullable=False,
        index=True,
    )
    created_by_admin_id: Mapped[str | None] = mapped_column(
        String(128),
        ForeignKey("admins.id"),
        nullable=True,
    )
    document_id: Mapped[str | None] = mapped_column(
        String(128),
        ForeignKey("documents.id"),
        nullable=True,
        index=True,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    run_after: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    worker_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    payload_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class WorkerHeartbeat(Base):
    """Last-seen heartbeat for an independent job worker process."""

    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    meta_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)


class KnowledgeSourceBinding(Base):
    """Explicit source scope bound to a knowledge base (consumed by M3 sync)."""

    __tablename__ = "knowledge_source_bindings"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    knowledge_base_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("knowledge_bases.id"),
        nullable=False,
        index=True,
    )
    source_type: Mapped[str] = mapped_column(String(64), nullable=False)
    source_space_id: Mapped[str] = mapped_column(String(512), nullable=False)
    source_root_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    enabled: Mapped[bool] = mapped_column(nullable=False, default=True)
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class SyncRun(Base):
    """One sync attempt for a single knowledge source binding."""

    __tablename__ = "sync_runs"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    knowledge_base_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("knowledge_bases.id"),
        nullable=False,
        index=True,
    )
    binding_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("knowledge_source_bindings.id"),
        nullable=False,
        index=True,
    )
    job_id: Mapped[str | None] = mapped_column(
        String(128),
        ForeignKey("jobs.id"),
        nullable=True,
        index=True,
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="running")
    cursor: Mapped[str | None] = mapped_column(String(512), nullable=True)
    checkpoint_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    success_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skip_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    fail_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class DocumentPreview(Base):
    """Short-lived upload preview owned by an admin for one knowledge base."""

    __tablename__ = "document_previews"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    admin_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("admins.id"),
        nullable=False,
        index=True,
    )
    knowledge_base_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("knowledge_bases.id"),
        nullable=False,
        index=True,
    )
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_bytes: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    media_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    chunk_config_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    chunk_config_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    committed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class DocumentImport(Base):
    """An owned, temporary import input and the outcome of its parse job."""

    __tablename__ = "document_imports"
    __table_args__ = (
        UniqueConstraint("admin_id", "knowledge_base_id", "request_key"),
        CheckConstraint(_SEARCHABLE_PDF_PAIR, name="searchable_pdf_pair"),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    job_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("jobs.id", ondelete="CASCADE"), unique=True
    )
    admin_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("admins.id", ondelete="CASCADE")
    )
    knowledge_base_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("knowledge_bases.id", ondelete="CASCADE")
    )
    request_key: Mapped[str] = mapped_column(String(128))
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    replacement_target_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    file_format: Mapped[str] = mapped_column(String(16))
    filename: Mapped[str] = mapped_column(String(512))
    title: Mapped[str] = mapped_column(String(512))
    size_bytes: Mapped[int] = mapped_column(Integer)
    content_bytes: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    searchable_pdf_bytes: Mapped[bytes | None] = mapped_column(
        LargeBinary, deferred=True
    )
    searchable_pdf_sha256: Mapped[str | None] = mapped_column(String(64))
    chunk_config_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    preview_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    preview_fingerprint: Mapped[str | None] = mapped_column(String(64))
    receipt_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    discarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    binding_id: Mapped[str | None] = mapped_column(
        String(128), ForeignKey("knowledge_source_bindings.id")
    )
    link_url: Mapped[str | None] = mapped_column(Text)
    cloud_snapshot_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )


class CloudDocumentSource(Base):
    """Approved scope and access state for a canonical cloud document."""

    __tablename__ = "cloud_document_sources"

    document_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    binding_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("knowledge_source_bindings.id"), index=True
    )
    approval_key: Mapped[str] = mapped_column(String(64))
    object_id: Mapped[str] = mapped_column(String(160))
    node_id: Mapped[str] = mapped_column(String(160))
    remote_revision: Mapped[int] = mapped_column(BigInteger)
    generation: Mapped[int] = mapped_column(BigInteger)
    allowed: Mapped[bool] = mapped_column()
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    next_check_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    check_outcome: Mapped[str] = mapped_column(String(32))
    check_job_id: Mapped[str | None] = mapped_column(String(128))
    sync_managed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sync_active_revision_id: Mapped[str | None] = mapped_column(String(128))
    sync_remote_revision: Mapped[int | None] = mapped_column(BigInteger)


class DocumentRevisionInput(Base):
    """Replayable input and normalized source for one immutable revision."""

    __tablename__ = "document_revision_inputs"
    __table_args__ = (
        CheckConstraint(_SEARCHABLE_PDF_PAIR, name="searchable_pdf_pair"),
    )

    revision_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("document_revisions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    file_format: Mapped[str] = mapped_column(String(16))
    content_bytes: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    searchable_pdf_bytes: Mapped[bytes | None] = mapped_column(
        LargeBinary, deferred=True
    )
    searchable_pdf_sha256: Mapped[str | None] = mapped_column(String(64))
    source_digest: Mapped[str] = mapped_column(String(64))
    parser_version: Mapped[str] = mapped_column(String(128))
    normalized_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    cloud_approval_key: Mapped[str | None] = mapped_column(String(64))
    cloud_source_revision: Mapped[int | None] = mapped_column(BigInteger)


class DocumentSourceContent(Base):
    """Exact parser input retained for future reparse under a new ChunkConfig."""

    __tablename__ = "document_source_contents"

    document_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("documents.id"),
        primary_key=True,
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    encoding: Mapped[str] = mapped_column(String(32), nullable=False, default="utf-8")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class KnowledgeBaseChunkConfig(Base):
    """Per-knowledge-base default ChunkConfig JSON and stable hash."""

    __tablename__ = "knowledge_base_chunk_configs"

    knowledge_base_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("knowledge_bases.id"),
        primary_key=True,
    )
    config_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    config_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    updated_by: Mapped[str] = mapped_column(String(128), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class EvaluationDataset(Base):
    """A named collection of immutable evaluation dataset versions."""

    __tablename__ = "evaluation_datasets"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    created_by_admin_id: Mapped[str | None] = mapped_column(
        String(128), ForeignKey("admins.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class EvaluationDatasetVersion(Base):
    """An imported dataset and its original annotation identities."""

    __tablename__ = "evaluation_dataset_versions"
    __table_args__ = (
        UniqueConstraint(
            "dataset_id", "version_number", name="uq_evaluation_dataset_version_number"
        ),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    dataset_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("evaluation_datasets.id", ondelete="CASCADE")
    )
    version_number: Mapped[int] = mapped_column(Integer)
    source_knowledge_base_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("knowledge_bases.id")
    )
    content_digest: Mapped[str] = mapped_column(String(64))
    cases_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class EvaluationRun(Base):
    """Immutable execution inputs and the durable Job for an evaluation."""

    __tablename__ = "evaluation_runs"
    __table_args__ = (
        UniqueConstraint(
            "created_by_admin_id", "submission_key", name="uq_evaluation_submission"
        ),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    job_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("jobs.id", ondelete="CASCADE"), unique=True
    )
    dataset_version_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("evaluation_dataset_versions.id", ondelete="CASCADE")
    )
    created_by_admin_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("admins.id", ondelete="CASCADE")
    )
    submission_key: Mapped[str] = mapped_column(String(128))
    request_digest: Mapped[str] = mapped_column(String(64))
    snapshot_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    terminal_reason: Mapped[str | None] = mapped_column(String(64))
    missing_worker_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class EvaluationRunCase(Base):
    """Independently fenced retrieval and generation receipts for one case."""

    __tablename__ = "evaluation_run_cases"
    __table_args__ = (
        UniqueConstraint("run_id", "position", name="uq_evaluation_run_case_position"),
    )

    run_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("evaluation_runs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    case_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    position: Mapped[int] = mapped_column(Integer)
    retrieval_status: Mapped[str] = mapped_column(String(16), default="pending")
    retrieval_execution_id: Mapped[str | None] = mapped_column(String(32))
    retrieval_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    generation_status: Mapped[str] = mapped_column(String(16), default="pending")
    generation_execution_id: Mapped[str | None] = mapped_column(String(32))
    generation_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class EvaluationScoring(Base):
    """A scoring attempt on the saved results of one evaluation run."""

    __tablename__ = "evaluation_scoring"

    job_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True
    )
    run_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("evaluation_runs.id", ondelete="CASCADE"), index=True
    )
    config_key: Mapped[str] = mapped_column(String(64))
    config_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    scores_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    missing_worker_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )


class QueryFeedback(Base):
    """One explicit review per administrator and original response trace."""

    __tablename__ = "query_feedback"
    __table_args__ = (
        UniqueConstraint("admin_id", "trace_id", name="uq_query_feedback_admin_trace"),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    admin_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("admins.id", ondelete="CASCADE")
    )
    trace_id: Mapped[str] = mapped_column(String(128))
    knowledge_base_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("knowledge_bases.id", ondelete="CASCADE")
    )
    index_id: Mapped[str] = mapped_column(String(128))
    claims_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    question: Mapped[str] = mapped_column(Text)
    answer: Mapped[str | None] = mapped_column(Text)
    no_answer: Mapped[bool] = mapped_column()
    rating: Mapped[str] = mapped_column(String(16))
    categories: Mapped[list[str]] = mapped_column(JSONB)
    note: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(24))
    review_revision: Mapped[int] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class EvaluationCaseDraft(Base):
    """Editable annotation for one reviewed response."""

    __tablename__ = "evaluation_case_drafts"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    feedback_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("query_feedback.id", ondelete="CASCADE"), unique=True
    )
    reviewer_id: Mapped[str] = mapped_column(String(128), ForeignKey("admins.id"))
    revision: Mapped[int] = mapped_column()
    content: Mapped[dict[str, Any]] = mapped_column(JSONB)
    published_version_id: Mapped[str | None] = mapped_column(String(128))
    publication_digest: Mapped[str | None] = mapped_column(String(64))


class QueryPilotSettings(Base):
    """Database-wide automatic retrieval switch for a single library."""

    __tablename__ = "query_pilot_settings"

    knowledge_base_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
        primary_key=True,
    )
    enabled: Mapped[bool] = mapped_column()
    epoch: Mapped[int] = mapped_column()
    stage_version: Mapped[str] = mapped_column(String(64))
    policy_digest: Mapped[str | None] = mapped_column(String(64))
    updated_by: Mapped[str | None] = mapped_column(
        String(128), ForeignKey("admins.id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AskConversation(Base):
    """Explicitly retained history for an administrator and one library."""

    __tablename__ = "ask_conversations"
    __table_args__ = (
        UniqueConstraint(
            "admin_id", "client_conversation_id", name="uq_ask_conversation_client"
        ),
        UniqueConstraint("id", "scope_kind", name="uq_ask_conversation_scope"),
        CheckConstraint(
            "(scope_kind = 'whole' AND document_ids IS NULL) OR "
            "(scope_kind = 'documents' AND document_ids IS NOT NULL "
            "AND cardinality(document_ids) BETWEEN 1 AND 50)",
            name="document_scope",
        ),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    admin_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("admins.id", ondelete="CASCADE")
    )
    client_conversation_id: Mapped[str] = mapped_column(String(128))
    knowledge_base_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("knowledge_bases.id", ondelete="CASCADE")
    )
    scope_kind: Mapped[str] = mapped_column(String(16), server_default="whole")
    document_ids: Mapped[list[str] | None] = mapped_column(ARRAY(String(128)))
    request_digest: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(128))
    version: Mapped[int] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AskTurn(Base):
    """A once-only execution request and its authorized output."""

    __tablename__ = "ask_turns"
    __table_args__ = (
        UniqueConstraint(
            "conversation_id", "client_turn_id", name="uq_ask_turn_client"
        ),
        UniqueConstraint("conversation_id", "sequence", name="uq_ask_turn_sequence"),
        ForeignKeyConstraint(
            ["conversation_id", "scope_kind"],
            ["ask_conversations.id", "ask_conversations.scope_kind"],
            name="fk_ask_turn_conversation_scope",
            ondelete="CASCADE",
        ),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("ask_conversations.id", ondelete="CASCADE")
    )
    scope_kind: Mapped[str] = mapped_column(String(16), server_default="whole")
    client_turn_id: Mapped[str] = mapped_column(String(128))
    sequence: Mapped[int] = mapped_column()
    request_digest: Mapped[str] = mapped_column(String(64))
    question: Mapped[str] = mapped_column(Text)
    standalone_question: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(24))
    trace_id: Mapped[str] = mapped_column(String(128))
    index_id: Mapped[str | None] = mapped_column(String(128))
    evidence: Mapped[list[dict[str, str]]] = mapped_column(JSONB)
    context_evidence: Mapped[list[dict[str, str]]] = mapped_column(JSONB)
    context_turn_ids: Mapped[list[str]] = mapped_column(JSONB)
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    failure: Mapped[str | None] = mapped_column(String(64))
    execution_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CloudSyncSchedule(Base):
    """Schedule and active slot for an explicitly approved cloud binding."""

    __tablename__ = "cloud_sync_schedules"

    binding_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("knowledge_source_bindings.id", ondelete="CASCADE"),
        primary_key=True,
    )
    approval_key: Mapped[str] = mapped_column(String(64))
    version: Mapped[int] = mapped_column()
    enabled: Mapped[bool] = mapped_column()
    adopt_existing: Mapped[bool] = mapped_column()
    interval_minutes: Mapped[int] = mapped_column()
    next_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    blocked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused_reason: Mapped[str | None] = mapped_column(String(64))
    active_job_id: Mapped[str | None] = mapped_column(
        String(128), ForeignKey("jobs.id", ondelete="SET NULL")
    )


class CloudSyncRunItem(Base):
    """One canonical document and its publication checkpoint."""

    __tablename__ = "cloud_sync_run_items"

    run_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("sync_runs.id", ondelete="CASCADE"), primary_key=True
    )
    object_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    document_id: Mapped[str] = mapped_column(String(128))
    revision_id: Mapped[str | None] = mapped_column(String(128))
    base_active_revision_id: Mapped[str | None] = mapped_column(String(128))
    remote_revision: Mapped[int | None] = mapped_column(BigInteger)
    source_generation: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(24))
    index_version_id: Mapped[str | None] = mapped_column(String(128))
    phase_reason: Mapped[str | None] = mapped_column(String(64))


class CloudSyncRequest(Base):
    """Durable idempotency key for a manual request even if it joins an active job."""

    __tablename__ = "cloud_sync_requests"

    admin_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("admins.id", ondelete="CASCADE"), primary_key=True
    )
    binding_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("knowledge_source_bindings.id", ondelete="CASCADE"),
        primary_key=True,
    )
    client_request_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    job_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("jobs.id", ondelete="CASCADE")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
