"""Binding PUT replace must not be blocked by historical sync_runs FKs."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.admin.service import AdminCatalogService
from rag_anchor.config import Settings
from rag_anchor.db.models import KnowledgeSourceBinding, SyncRun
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


def test_replace_bindings_after_sync_run_soft_deletes(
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
    original_id = binding.id

    docs = [
        {"external_id": "a.md", "title": "A", "content": "# A\n\nhello a\n"},
    ]

    def factory(_b: KnowledgeSourceBinding) -> FixtureRemoteAdapter:
        return FixtureRemoteAdapter.from_mapping(
            {
                "space_id": "demo-space",
                "page_size": 10,
                "complete": True,
                "documents": docs,
            }
        )

    SyncService(db_session, settings, adapter_factory=factory).run_knowledge_base(
        "default", job_id=None
    )
    db_session.commit()

    runs = list(
        db_session.scalars(select(SyncRun).where(SyncRun.binding_id == original_id))
    )
    assert runs, "expected at least one sync_run tied to the original binding"

    admin = AdminCatalogService(db_session)
    replaced = admin.replace_source_bindings(
        "default",
        [
            (
                FIXTURE_SOURCE_TYPE,
                "demo-space-2",
                None,
                True,
            )
        ],
    )
    db_session.commit()

    assert len(replaced) == 1
    assert replaced[0].id != original_id
    assert replaced[0].source_space_id == "demo-space-2"

    soft = db_session.get(KnowledgeSourceBinding, original_id)
    assert soft is not None
    assert soft.deleted_at is not None
    assert soft.enabled is False

    # Historical FK target still resolvable.
    for run in runs:
        db_session.refresh(run)
        assert run.binding_id == original_id
        assert db_session.get(KnowledgeSourceBinding, run.binding_id) is not None

    listed = admin.list_source_bindings("default")
    assert [item.id for item in listed] == [replaced[0].id]
