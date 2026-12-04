"""Ingestion service: parse, chunk, and stage ready document revisions."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from sqlalchemy.orm import Session

from rag_anchor.db.bootstrap import ensure_default_knowledge_base
from rag_anchor.db.models import DocumentRetirement
from rag_anchor.db.repositories import (
    ChunkRecord,
    DocumentRecord,
    DocumentRepository,
    RevisionRecord,
    SqlAlchemyDocumentRepository,
    lock_knowledge_base,
)
from rag_anchor.documents.chunk_config import ChunkConfig, default_token_counter
from rag_anchor.documents.chunking import Chunker, StructureChunker
from rag_anchor.documents.models import (
    ChunkDraft,
    ParsedDocument,
    ReadyRevisionResult,
    SourceDocument,
)
from rag_anchor.documents.parsers import parse_source

_DOCUMENT_NAMESPACE = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")


class IngestionService(Protocol):
    """Stage a SourceDocument into a ready revision (no publish)."""

    def ingest(
        self, source: SourceDocument, knowledge_base_id: str
    ) -> ReadyRevisionResult: ...


def document_id_for(knowledge_base_id: str, source_type: str, external_id: str) -> str:
    """Deterministic document id from ``(knowledge_base_id, source_type, external_id)``.

    ``external_id`` must be unique per ``source_type`` within a knowledge base
    across all source bindings. Sync rejects cross-binding collisions rather than
    silently sharing one Document row.
    """

    return str(
        uuid.uuid5(
            _DOCUMENT_NAMESPACE,
            f"{knowledge_base_id}:{source_type}:{external_id}",
        )
    )


def revision_id_for(document_id: str, content_hash: str, chunk_config_hash: str) -> str:
    """Deterministic revision id from the build identity."""

    return str(
        uuid.uuid5(
            _DOCUMENT_NAMESPACE,
            f"{document_id}:{content_hash}:{chunk_config_hash}",
        )
    )


def chunk_id_for(revision_id: str, position: int) -> str:
    return str(uuid.uuid5(_DOCUMENT_NAMESPACE, f"{revision_id}:{position}"))


@dataclass(slots=True)
class DefaultIngestionService:
    """Parse → chunk → persist pending revision → mark ready.

    Never publishes and never creates embeddings. On failure the revision is
    left as ``failed`` (or never promoted) and ``document.active_revision_id``
    is preserved.
    """

    repository: DocumentRepository
    chunker: Chunker
    chunk_config: ChunkConfig
    session: Session | None = None

    @classmethod
    def create(
        cls,
        session: Session,
        chunk_config: ChunkConfig | None = None,
    ) -> DefaultIngestionService:
        config = chunk_config or ChunkConfig()
        chunker = StructureChunker(config=config, token_counter=default_token_counter())
        return cls(
            repository=SqlAlchemyDocumentRepository(session),
            chunker=chunker,
            chunk_config=config,
            session=session,
        )

    def ingest(
        self,
        source: SourceDocument,
        knowledge_base_id: str,
        *,
        content_hash: str | None = None,
    ) -> ReadyRevisionResult:
        if self.session is not None:
            ensure_default_knowledge_base(self.session)

        parsed = parse_source(source)
        if content_hash is not None:
            parsed = replace(parsed, content_hash=content_hash)
        return self.persist_prepared(
            knowledge_base_id,
            source_type=source.source_type,
            source_url=source.source_url,
            source_updated_at=source.source_updated_at,
            parsed=parsed,
            drafts=self.chunker.chunk(parsed),
        )

    def persist_prepared(
        self,
        knowledge_base_id: str,
        *,
        source_type: str,
        source_url: str,
        source_updated_at: datetime | None,
        parsed: ParsedDocument,
        drafts: tuple[ChunkDraft, ...],
        new_revision_id: str | None = None,
    ) -> ReadyRevisionResult:
        """Stage the exact drafts that have already been reviewed in a preview."""
        config_hash = self.chunk_config.stable_hash()

        document_id = document_id_for(
            knowledge_base_id, source_type, parsed.external_id
        )
        if self.session is not None:
            lock_knowledge_base(self.session, knowledge_base_id)
        existing = self.repository.get_document_by_identity(
            knowledge_base_id, source_type, parsed.external_id
        )
        if (
            existing is not None
            and self.session is not None
            and self.session.get(
                DocumentRetirement, existing.id, populate_existing=True
            )
            is not None
        ):
            raise ValueError("document is retired")
        previous_active = existing.active_revision_id if existing else None

        document = self.repository.upsert_document(
            DocumentRecord(
                id=document_id if existing is None else existing.id,
                knowledge_base_id=knowledge_base_id,
                source_type=source_type,
                external_id=parsed.external_id,
                title=parsed.title,
                source_url=source_url,
                # Never promote active from Task 3; preserve prior pointer.
                active_revision_id=None if existing is None else None,
            )
        )
        # Explicitly preserve prior active pointer if upsert cleared nothing:
        if (
            previous_active is not None
            and document.active_revision_id != previous_active
        ):
            # upsert_document only overwrites active when non-None is passed;
            # we passed None so the prior value remains. Re-read for safety.
            document = (
                self.repository.get_document_by_identity(
                    knowledge_base_id, source_type, parsed.external_id
                )
                or document
            )

        found = (
            self.repository.find_revision_by_build_identity(
                document.id, parsed.content_hash, config_hash
            )
            if new_revision_id is None
            else None
        )
        if found is not None and found.status == "purged":
            raise ValueError("document revision was soft-deleted")
        if found is not None and found.status in {"ready", "active", "inactive"}:
            chunks = self.repository.list_chunks(found.id)
            if found.status != "active":
                self.repository.set_revision_status(found.id, "ready")
            return ReadyRevisionResult(
                document_id=document.id,
                revision_id=found.id,
                chunk_count=len(chunks),
                status="ready",
            )

        revision_id = new_revision_id or revision_id_for(
            document.id, parsed.content_hash, config_hash
        )
        if found is not None and found.status in {"pending", "failed"}:
            revision = self.repository.set_revision_status(found.id, "pending")
        else:
            revision = self.repository.create_revision(
                RevisionRecord(
                    id=revision_id,
                    document_id=document.id,
                    content_hash=parsed.content_hash,
                    chunk_config_hash=config_hash,
                    chunk_config_json=self.chunk_config.to_json_dict(),
                    status="pending",
                    source_updated_at=source_updated_at,
                )
            )

        try:
            chunk_records = tuple(
                ChunkRecord(
                    id=chunk_id_for(revision.id, draft.position),
                    revision_id=revision.id,
                    position=draft.position,
                    text=draft.text,
                    token_count=draft.token_count,
                    metadata={
                        **dict(draft.metadata),
                        **(
                            {"source_location": draft.source_location}
                            if draft.source_location is not None
                            else {}
                        ),
                        "heading_path": "/".join(draft.heading_path),
                        "chunk_config_hash": config_hash,
                    },
                )
                for draft in drafts
            )
            if not chunk_records:
                raise ValueError("ingestion produced no chunks")
            persisted = self.repository.replace_chunks(revision.id, chunk_records)
            ready = self.repository.set_revision_status(revision.id, "ready")
            # Preserve old active pointer — never publish here.
            final_document = self.repository.get_document_by_identity(
                knowledge_base_id, source_type, parsed.external_id
            )
            if (
                final_document is not None
                and previous_active is not None
                and final_document.active_revision_id != previous_active
            ):
                self.repository.upsert_document(
                    DocumentRecord(
                        id=final_document.id,
                        knowledge_base_id=final_document.knowledge_base_id,
                        source_type=final_document.source_type,
                        external_id=final_document.external_id,
                        title=final_document.title,
                        source_url=final_document.source_url,
                        active_revision_id=previous_active,
                    )
                )
            return ReadyRevisionResult(
                document_id=document.id,
                revision_id=ready.id,
                chunk_count=len(persisted),
                status="ready",
            )
        except Exception:
            try:
                self.repository.set_revision_status(revision.id, "failed")
            except Exception:
                pass
            # Ensure active pointer unchanged
            if previous_active is not None:
                current = self.repository.get_document_by_identity(
                    knowledge_base_id, source_type, parsed.external_id
                )
                if (
                    current is not None
                    and current.active_revision_id != previous_active
                ):
                    self.repository.upsert_document(
                        DocumentRecord(
                            id=current.id,
                            knowledge_base_id=current.knowledge_base_id,
                            source_type=current.source_type,
                            external_id=current.external_id,
                            title=current.title,
                            source_url=current.source_url,
                            active_revision_id=previous_active,
                        )
                    )
            raise
