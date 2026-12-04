"""Fail-closed sync: partial ready revisions must not survive a failed run."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.config import Settings
from rag_anchor.db.models import DocumentRevision, KnowledgeSourceBinding
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.documents.models import SourceDocument
from rag_anchor.embeddings.indexing import DefaultIndexingService
from rag_anchor.sources.contracts import DocumentRef, Page
from rag_anchor.sources.remote import FIXTURE_SOURCE_TYPE
from rag_anchor.sync.service import SyncService

pytestmark = pytest.mark.integration


def _settings(migrated_database: Settings) -> Settings:
    return Settings(
        database_url=migrated_database.database_url,
        default_knowledge_base_id="default",
        chunk_size=64,
        chunk_overlap=8,
        chunk_min_size=4,
        chunk_max_size=120,
        embedding_provider="fake",
        embedding_dimensions=8,
        embedding_model_key="fake-hash-v1",
        embedding_version="fake-v1",
        embedding_batch_size=4,
        answer_provider="fake",
        ready_check_ttl_seconds=0,
        jobs_sync=True,
    )


class _BoomAfterFirstPageAdapter:
    """Yields one page successfully, then raises on the next list call."""

    def __init__(self) -> None:
        self._calls = 0
        self._doc = SourceDocument(
            source_type=FIXTURE_SOURCE_TYPE,
            external_id="partial.md",
            title="Partial",
            source_url="fixture://boom/partial.md",
            content="# Partial\n\nbody that must not publish after failure\n",
            source_updated_at=None,
            metadata={"space_id": "boom-space"},
        )

    def list_document_refs(
        self,
        *,
        space_id: str,
        root_id: str | None,
        cursor: str | None,
    ) -> Page:
        del space_id, root_id
        self._calls += 1
        if self._calls == 1:
            return Page(
                items=(
                    DocumentRef(
                        external_id=self._doc.external_id,
                        title=self._doc.title,
                        source_url=self._doc.source_url,
                    ),
                ),
                next_cursor="more",
                complete=False,
            )
        raise RuntimeError("simulated sync failure after partial page")

    def fetch_document(self, ref: DocumentRef) -> SourceDocument:
        del ref
        return self._doc

    def content_fingerprint(self, doc: SourceDocument) -> str:
        from rag_anchor.documents.parsers import content_hash

        return content_hash(doc.content)


def test_sync_failure_discards_partial_ready_and_keeps_old_active(
    db_session: Session, migrated_database: Settings
) -> None:
    settings = _settings(migrated_database)

    # Seed an already-active document that must survive the failed sync.
    ingest = DefaultIngestionService.create(
        db_session, chunk_config=settings.chunk_config()
    )
    prior = SourceDocument(
        source_type=FIXTURE_SOURCE_TYPE,
        external_id="prior-active.md",
        title="Prior",
        source_url="fixture://boom/prior-active.md",
        content="# Prior\n\nstable active body\n",
        source_updated_at=None,
        metadata={"space_id": "boom-space"},
    )
    staged = ingest.ingest(prior, "default")
    db_session.commit()
    DefaultIndexingService.create(db_session, settings=settings).build_index("default")
    db_session.commit()

    prior_rev = db_session.get(DocumentRevision, staged.revision_id)
    assert prior_rev is not None
    assert prior_rev.status == "active"
    prior_active_id = prior_rev.id

    binding = KnowledgeSourceBinding(
        id=str(uuid4()),
        knowledge_base_id="default",
        source_type=FIXTURE_SOURCE_TYPE,
        source_space_id="boom-space",
        source_root_id=None,
        enabled=True,
    )
    db_session.add(binding)
    db_session.commit()

    adapter = _BoomAfterFirstPageAdapter()

    def factory(_binding: KnowledgeSourceBinding) -> _BoomAfterFirstPageAdapter:
        return adapter

    with pytest.raises(RuntimeError, match="simulated sync failure"):
        SyncService(db_session, settings, adapter_factory=factory).run_knowledge_base(
            "default", job_id=None
        )
    db_session.commit()

    ready_or_partial = list(
        db_session.scalars(
            select(DocumentRevision).where(DocumentRevision.status == "ready")
        )
    )
    assert ready_or_partial == []

    failed_partial = list(
        db_session.scalars(
            select(DocumentRevision).where(
                DocumentRevision.status == "failed",
            )
        )
    )
    assert any(row.id != prior_active_id for row in failed_partial)

    still_active = db_session.get(DocumentRevision, prior_active_id)
    assert still_active is not None
    assert still_active.status == "active"
