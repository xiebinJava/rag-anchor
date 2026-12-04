"""external_id must not be shared across bindings of the same source_type."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from rag_anchor.config import Settings
from rag_anchor.db.models import KnowledgeSourceBinding
from rag_anchor.jobs.retry import PermanentJobError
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


def test_second_binding_rejects_shared_external_id(
    db_session: Session, migrated_database: Settings
) -> None:
    settings = _settings(migrated_database)
    binding_a = KnowledgeSourceBinding(
        id=str(uuid4()),
        knowledge_base_id="default",
        source_type=FIXTURE_SOURCE_TYPE,
        source_space_id="space-a",
        source_root_id="root-a",
        enabled=True,
    )
    binding_b = KnowledgeSourceBinding(
        id=str(uuid4()),
        knowledge_base_id="default",
        source_type=FIXTURE_SOURCE_TYPE,
        source_space_id="space-b",
        source_root_id="root-b",
        enabled=True,
    )
    db_session.add_all([binding_a, binding_b])
    db_session.commit()

    shared = {
        "external_id": "shared.md",
        "title": "Shared",
        "content": "# Shared\n\ncollision body\n",
        "source_url": "fixture://space-a/shared.md",
    }

    def factory(binding: KnowledgeSourceBinding) -> FixtureRemoteAdapter:
        space = "space-a" if binding.id == binding_a.id else "space-b"
        root = "root-a" if binding.id == binding_a.id else "root-b"
        doc = dict(shared)
        doc["source_url"] = f"fixture://{space}/shared.md"
        return FixtureRemoteAdapter.from_mapping(
            {
                "space_id": space,
                "root_id": root,
                "page_size": 10,
                "complete": True,
                "documents": [doc],
            }
        )

    # Sync only binding A first by temporarily disabling B.
    binding_b.enabled = False
    db_session.commit()
    SyncService(db_session, settings, adapter_factory=factory).run_knowledge_base(
        "default", job_id=None
    )
    db_session.commit()

    binding_b.enabled = True
    binding_a.enabled = False
    db_session.commit()
    with pytest.raises(PermanentJobError, match="document identity collision"):
        SyncService(db_session, settings, adapter_factory=factory).run_knowledge_base(
            "default", job_id=None
        )
