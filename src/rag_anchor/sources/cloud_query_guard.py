"""Recheck synchronized sources before generation and before returning an answer."""

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.api.exceptions import DocumentImportError, IndexUnavailableError
from rag_anchor.config import Settings
from rag_anchor.db.models import (
    Chunk,
    ChunkEmbedding,
    CloudDocumentSource,
    Document,
    DocumentRevision,
)
from rag_anchor.evaluation.datasets import Annotation, EvaluationAccess
from rag_anchor.rag.readiness import ensure_queryable
from rag_anchor.sources.cloud_docs import CLOUD_SOURCE_TYPE


class CloudQueryGuard:
    def __init__(self, factory: sessionmaker[Session], settings: Settings) -> None:
        self.factory = factory
        self.access = EvaluationAccess(factory, settings)

    def confirm(
        self,
        kb_id: str,
        index_id: str,
        chunks: tuple[str, ...],
        *,
        deadline: float | None = None,
    ) -> None:
        if not chunks:
            return
        with self.factory() as session:
            rows = session.execute(
                select(
                    Document.id,
                    DocumentRevision.id,
                    DocumentRevision.content_hash,
                    CloudDocumentSource.sync_managed_at,
                )
                .join(DocumentRevision, DocumentRevision.document_id == Document.id)
                .join(Chunk, Chunk.revision_id == DocumentRevision.id)
                .join(
                    CloudDocumentSource, CloudDocumentSource.document_id == Document.id
                )
                .where(
                    Chunk.id.in_(chunks),
                    Document.knowledge_base_id == kb_id,
                    Document.source_type == CLOUD_SOURCE_TYPE,
                )
                .distinct()
            ).all()
            if not any(managed is not None for _, _, _, managed in rows):
                return
            refs = {
                Annotation(doc, revision, digest) for doc, revision, digest, _ in rows
            }
            readable = self.access.readable(
                session, kb_id, tuple(refs), deadline=deadline
            )
            if readable != refs:
                raise DocumentImportError("source_access_revoked", 403)
            _, active = ensure_queryable(session, knowledge_base_id=kb_id)
            if active.id != index_id:
                raise IndexUnavailableError("cloud index changed during the answer")
            members = set(
                session.scalars(
                    select(ChunkEmbedding.chunk_id).where(
                        ChunkEmbedding.index_version_id == index_id,
                        ChunkEmbedding.chunk_id.in_(chunks),
                    )
                )
            )
            if members != set(chunks):
                raise IndexUnavailableError("cloud evidence is no longer published")
