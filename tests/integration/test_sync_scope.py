"""Sync scope fail-closed and incomplete-sweep gate (Postgres)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from rag_anchor.config import Settings
from rag_anchor.db.models import Document, KnowledgeSourceBinding
from rag_anchor.jobs.retry import PermanentJobError
from rag_anchor.sources.contracts import ScopeError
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


def test_disabled_bindings_are_not_synced(
    db_session: Session, migrated_database: Settings
) -> None:
    settings = _settings(migrated_database)
    binding = KnowledgeSourceBinding(
        id=str(uuid4()),
        knowledge_base_id="default",
        source_type=FIXTURE_SOURCE_TYPE,
        source_space_id="demo-space",
        source_root_id=None,
        enabled=False,
    )
    db_session.add(binding)
    db_session.commit()

    with pytest.raises(PermanentJobError, match="no enabled source bindings"):
        SyncService(db_session, settings).run_knowledge_base("default", job_id=None)


def test_scope_error_does_not_write_documents(
    db_session: Session, migrated_database: Settings
) -> None:
    settings = _settings(migrated_database)
    binding = KnowledgeSourceBinding(
        id=str(uuid4()),
        knowledge_base_id="default",
        source_type=FIXTURE_SOURCE_TYPE,
        source_space_id="demo-space",
        source_root_id=None,
        enabled=True,
    )
    db_session.add(binding)
    db_session.commit()

    def factory(_binding: KnowledgeSourceBinding) -> FixtureRemoteAdapter:
        return FixtureRemoteAdapter.from_mapping(
            {
                "space_id": "demo-space",
                "scope_error": True,
                "documents": [
                    {
                        "external_id": "should-not-land.md",
                        "title": "Nope",
                        "content": "# Nope\n",
                    }
                ],
            }
        )

    with pytest.raises(ScopeError):
        SyncService(db_session, settings, adapter_factory=factory).run_knowledge_base(
            "default", job_id=None
        )
    from sqlalchemy import select

    docs = list(
        db_session.scalars(
            select(Document).where(Document.source_type == FIXTURE_SOURCE_TYPE)
        )
    )
    assert docs == []
