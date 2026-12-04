"""Empty-source / all-deleted sync must publish empty index, not fail the job."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from rag_anchor.config import Settings
from rag_anchor.db.models import (
    ChunkEmbedding,
    Document,
    DocumentRevision,
    IndexVersion,
    KnowledgeBase,
    KnowledgeSourceBinding,
)
from rag_anchor.sources.remote import FIXTURE_SOURCE_TYPE, FixtureRemoteAdapter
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


def _binding(session: Session, space: str = "demo-space") -> KnowledgeSourceBinding:
    row = KnowledgeSourceBinding(
        id=str(uuid4()),
        knowledge_base_id="default",
        source_type=FIXTURE_SOURCE_TYPE,
        source_space_id=space,
        source_root_id=None,
        enabled=True,
    )
    session.add(row)
    session.commit()
    return row


def _factory(docs: list[dict[str, str]], *, complete: bool = True):
    def factory(_b: KnowledgeSourceBinding) -> FixtureRemoteAdapter:
        return FixtureRemoteAdapter.from_mapping(
            {
                "space_id": "demo-space",
                "page_size": 10,
                "complete": complete,
                "documents": docs,
            }
        )

    return factory


def test_empty_source_sync_publishes_empty_index(
    db_session: Session, migrated_database: Settings
) -> None:
    """Complete sweep of an empty source must succeed with a zero-embedding index."""

    settings = _settings(migrated_database)
    _binding(db_session)

    SyncService(db_session, settings, adapter_factory=_factory([])).run_knowledge_base(
        "default", job_id=None
    )
    db_session.commit()

    kb = db_session.get(KnowledgeBase, "default")
    assert kb is not None
    assert kb.active_index_version_id is not None
    index = db_session.get(IndexVersion, kb.active_index_version_id)
    assert index is not None
    assert index.status == "active"
    embedding_count = db_session.scalar(
        select(func.count())
        .select_from(ChunkEmbedding)
        .where(ChunkEmbedding.index_version_id == index.id)
    )
    assert embedding_count == 0


def test_all_deleted_sync_supersedes_prior_index(
    db_session: Session, migrated_database: Settings
) -> None:
    """After all docs are removed, sync must publish empty and retire prior active."""

    settings = _settings(migrated_database)
    _binding(db_session)
    docs = [
        {"external_id": "gone.md", "title": "Gone", "content": "# Gone\n\nbody\n"},
    ]

    SyncService(
        db_session, settings, adapter_factory=_factory(docs)
    ).run_knowledge_base("default", job_id=None)
    db_session.commit()

    kb = db_session.get(KnowledgeBase, "default")
    assert kb is not None
    prior_index_id = kb.active_index_version_id
    assert prior_index_id is not None
    prior_embeddings = db_session.scalar(
        select(func.count())
        .select_from(ChunkEmbedding)
        .where(ChunkEmbedding.index_version_id == prior_index_id)
    )
    assert prior_embeddings and prior_embeddings > 0

    SyncService(db_session, settings, adapter_factory=_factory([])).run_knowledge_base(
        "default", job_id=None
    )
    db_session.commit()

    db_session.expire_all()
    kb = db_session.get(KnowledgeBase, "default")
    assert kb is not None
    assert kb.active_index_version_id is not None
    assert kb.active_index_version_id != prior_index_id

    new_index = db_session.get(IndexVersion, kb.active_index_version_id)
    assert new_index is not None
    assert new_index.status == "active"
    old_index = db_session.get(IndexVersion, prior_index_id)
    assert old_index is not None
    assert old_index.status == "inactive"

    new_embeddings = db_session.scalar(
        select(func.count())
        .select_from(ChunkEmbedding)
        .where(ChunkEmbedding.index_version_id == new_index.id)
    )
    assert new_embeddings == 0

    gone = db_session.scalars(
        select(Document).where(Document.external_id == "gone.md")
    ).one()
    assert gone.active_revision_id is None
    statuses = list(
        db_session.scalars(
            select(DocumentRevision.status).where(
                DocumentRevision.document_id == gone.id
            )
        )
    )
    assert "active" not in statuses
    assert "ready" not in statuses
