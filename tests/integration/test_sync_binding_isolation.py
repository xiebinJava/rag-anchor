"""Binding-scoped deactivate: same source_type, different space/root."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.config import Settings
from rag_anchor.db.models import Document, KnowledgeSourceBinding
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


def test_complete_sweep_does_not_deactivate_other_same_type_binding(
    db_session: Session, migrated_database: Settings
) -> None:
    """Two fixture_remote bindings with different spaces must not cross-deactivate."""

    settings = _settings(migrated_database)
    space_a = KnowledgeSourceBinding(
        id=str(uuid4()),
        knowledge_base_id="default",
        source_type=FIXTURE_SOURCE_TYPE,
        source_space_id="space-a",
        source_root_id="root-a",
        enabled=True,
    )
    space_b = KnowledgeSourceBinding(
        id=str(uuid4()),
        knowledge_base_id="default",
        source_type=FIXTURE_SOURCE_TYPE,
        source_space_id="space-b",
        source_root_id="root-b",
        enabled=True,
    )
    db_session.add_all([space_a, space_b])
    db_session.commit()

    docs_a = [
        {
            "external_id": "a-keep.md",
            "title": "A Keep",
            "content": "# A Keep\n\nbody a\n",
            "source_url": "fixture://space-a/a-keep.md",
        },
        {
            "external_id": "a-drop.md",
            "title": "A Drop",
            "content": "# A Drop\n\nbody a drop\n",
            "source_url": "fixture://space-a/a-drop.md",
        },
    ]
    docs_b = [
        {
            "external_id": "b-keep.md",
            "title": "B Keep",
            "content": "# B Keep\n\nbody b\n",
            "source_url": "fixture://space-b/b-keep.md",
        }
    ]

    def factory(binding: KnowledgeSourceBinding) -> FixtureRemoteAdapter:
        if binding.id == space_a.id:
            return FixtureRemoteAdapter.from_mapping(
                {
                    "space_id": "space-a",
                    "root_id": "root-a",
                    "page_size": 10,
                    "complete": True,
                    "documents": docs_a,
                }
            )
        return FixtureRemoteAdapter.from_mapping(
            {
                "space_id": "space-b",
                "root_id": "root-b",
                "page_size": 10,
                "complete": True,
                "documents": docs_b,
            }
        )

    SyncService(db_session, settings, adapter_factory=factory).run_knowledge_base(
        "default", job_id=None
    )
    db_session.commit()

    # Shrink only space-a; space-b must remain active.
    docs_a_shrunk = [docs_a[0]]

    def shrunk_factory(binding: KnowledgeSourceBinding) -> FixtureRemoteAdapter:
        if binding.id == space_a.id:
            return FixtureRemoteAdapter.from_mapping(
                {
                    "space_id": "space-a",
                    "root_id": "root-a",
                    "page_size": 10,
                    "complete": True,
                    "documents": docs_a_shrunk,
                }
            )
        return FixtureRemoteAdapter.from_mapping(
            {
                "space_id": "space-b",
                "root_id": "root-b",
                "page_size": 10,
                "complete": True,
                "documents": docs_b,
            }
        )

    SyncService(
        db_session, settings, adapter_factory=shrunk_factory
    ).run_knowledge_base("default", job_id=None)
    db_session.commit()

    drop_a = db_session.scalars(
        select(Document).where(Document.external_id == "a-drop.md")
    ).one()
    keep_b = db_session.scalars(
        select(Document).where(Document.external_id == "b-keep.md")
    ).one()
    assert drop_a.active_revision_id is None
    assert keep_b.active_revision_id is not None
