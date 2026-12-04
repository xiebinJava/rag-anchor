"""Incremental sync, incomplete sweep gate, and full-sweep deactivate."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.admin.service import AdminCatalogService
from rag_anchor.config import Settings
from rag_anchor.db.models import Document, DocumentRevision, KnowledgeSourceBinding
from rag_anchor.rag.db_retrieval import build_default_pg_retriever
from rag_anchor.rag.retrieval_models import RetrievalRequest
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


def test_repeat_sync_skips_unchanged_revision(
    db_session: Session, migrated_database: Settings
) -> None:
    settings = _settings(migrated_database)
    _binding(db_session)
    docs = [
        {"external_id": "a.md", "title": "A", "content": "# A\n\nhello a\n"},
        {"external_id": "b.md", "title": "B", "content": "# B\n\nhello b\n"},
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

    service = SyncService(db_session, settings, adapter_factory=factory)
    service.run_knowledge_base("default", job_id=None)
    db_session.commit()
    first_revisions = list(
        db_session.scalars(
            select(DocumentRevision).where(DocumentRevision.status == "active")
        )
    )
    assert first_revisions
    first_ids = {r.id for r in first_revisions}

    service.run_knowledge_base("default", job_id=None)
    db_session.commit()
    second_ids = {
        r.id
        for r in db_session.scalars(
            select(DocumentRevision).where(DocumentRevision.status == "active")
        )
    }
    assert second_ids == first_ids


def test_incomplete_sweep_does_not_deactivate(
    db_session: Session, migrated_database: Settings
) -> None:
    settings = _settings(migrated_database)
    _binding(db_session)
    full_docs = [
        {"external_id": "keep.md", "title": "Keep", "content": "# Keep\n\nbody\n"},
        {"external_id": "drop.md", "title": "Drop", "content": "# Drop\n\nbody\n"},
    ]

    def full_factory(_b: KnowledgeSourceBinding) -> FixtureRemoteAdapter:
        return FixtureRemoteAdapter.from_mapping(
            {
                "space_id": "demo-space",
                "page_size": 10,
                "complete": True,
                "documents": full_docs,
            }
        )

    SyncService(db_session, settings, adapter_factory=full_factory).run_knowledge_base(
        "default", job_id=None
    )
    db_session.commit()

    def incomplete_factory(_b: KnowledgeSourceBinding) -> FixtureRemoteAdapter:
        return FixtureRemoteAdapter.from_mapping(
            {
                "space_id": "demo-space",
                "page_size": 10,
                "complete": False,
                "documents": [full_docs[0]],
            }
        )

    from rag_anchor.jobs.retry import PermanentJobError

    with pytest.raises(PermanentJobError, match="incomplete sync sweep"):
        SyncService(
            db_session, settings, adapter_factory=incomplete_factory
        ).run_knowledge_base("default", job_id=None)
    db_session.commit()

    drop = db_session.scalars(
        select(Document).where(Document.external_id == "drop.md")
    ).one()
    assert drop.active_revision_id is not None


def test_complete_sweep_deactivates_removed(
    db_session: Session, migrated_database: Settings
) -> None:
    settings = _settings(migrated_database)
    _binding(db_session)
    full_docs = [
        {"external_id": "keep.md", "title": "Keep", "content": "# Keep\n\nbody\n"},
        {"external_id": "drop.md", "title": "Drop", "content": "# Drop\n\nbody\n"},
    ]

    def full_factory(_b: KnowledgeSourceBinding) -> FixtureRemoteAdapter:
        return FixtureRemoteAdapter.from_mapping(
            {
                "space_id": "demo-space",
                "page_size": 10,
                "complete": True,
                "documents": full_docs,
            }
        )

    SyncService(db_session, settings, adapter_factory=full_factory).run_knowledge_base(
        "default", job_id=None
    )
    db_session.commit()
    dropped_document = db_session.scalars(
        select(Document).where(Document.external_id == "drop.md")
    ).one()
    published_revision = dropped_document.active_revision_id
    assert published_revision

    def shrunk_factory(_b: KnowledgeSourceBinding) -> FixtureRemoteAdapter:
        return FixtureRemoteAdapter.from_mapping(
            {
                "space_id": "demo-space",
                "page_size": 10,
                "complete": True,
                "documents": [full_docs[0]],
            }
        )

    SyncService(
        db_session, settings, adapter_factory=shrunk_factory
    ).run_knowledge_base("default", job_id=None)
    db_session.commit()

    drop = db_session.scalars(
        select(Document).where(Document.external_id == "drop.md")
    ).one()
    assert drop.active_revision_id is None
    statuses = list(
        db_session.scalars(
            select(DocumentRevision.status).where(
                DocumentRevision.document_id == drop.id
            )
        )
    )
    assert "active" not in statuses
    assert "ready" not in statuses

    # A source-only disappearance can recover when the same content returns.
    SyncService(db_session, settings, adapter_factory=full_factory).run_knowledge_base(
        "default", job_id=None
    )
    db_session.commit()
    db_session.refresh(drop)
    assert drop.active_revision_id == published_revision


def test_list_ref_fingerprint_skips_fetch(
    db_session: Session, migrated_database: Settings
) -> None:
    """When DocumentRef.content_fingerprint matches, sync must not fetch."""

    settings = _settings(migrated_database)
    _binding(db_session)
    docs = [
        {"external_id": "a.md", "title": "A", "content": "# A\n\nhello a\n"},
    ]
    fetch_calls: list[str] = []

    class CountingAdapter(FixtureRemoteAdapter):
        def fetch_document(self, ref):  # type: ignore[no-untyped-def]
            fetch_calls.append(ref.external_id)
            return super().fetch_document(ref)

    def factory(_b: KnowledgeSourceBinding) -> FixtureRemoteAdapter:
        return CountingAdapter.from_mapping(
            {
                "space_id": "demo-space",
                "page_size": 10,
                "complete": True,
                "documents": docs,
            }
        )

    service = SyncService(db_session, settings, adapter_factory=factory)
    service.run_knowledge_base("default", job_id=None)
    db_session.commit()
    first_fetches = list(fetch_calls)
    assert first_fetches == ["a.md"]

    fetch_calls.clear()
    service.run_knowledge_base("default", job_id=None)
    db_session.commit()
    assert fetch_calls == [], fetch_calls


def test_fingerprint_skip_respects_chunk_config_change(
    db_session: Session, migrated_database: Settings
) -> None:
    """Unchanged content must not skip when chunk_config_hash changes."""

    settings = _settings(migrated_database)
    _binding(db_session)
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

    service = SyncService(db_session, settings, adapter_factory=factory)
    service.run_knowledge_base("default", job_id=None)
    db_session.commit()
    first_ready = {
        r.id
        for r in db_session.scalars(
            select(DocumentRevision).where(
                DocumentRevision.status.in_(("ready", "active"))
            )
        )
    }
    assert first_ready

    changed = Settings(
        database_url=settings.database_url,
        default_knowledge_base_id=settings.default_knowledge_base_id,
        chunk_size=32,
        chunk_overlap=4,
        chunk_min_size=2,
        chunk_max_size=80,
        embedding_provider=settings.embedding_provider,
        embedding_dimensions=settings.embedding_dimensions,
        embedding_model_key=settings.embedding_model_key,
        embedding_version=settings.embedding_version,
        embedding_batch_size=settings.embedding_batch_size,
        answer_provider=settings.answer_provider,
        ready_check_ttl_seconds=0,
        jobs_sync=True,
    )
    assert changed.chunk_config().stable_hash() != settings.chunk_config().stable_hash()

    service2 = SyncService(db_session, changed, adapter_factory=factory)
    service2.run_knowledge_base("default", job_id=None)
    db_session.commit()
    second_ready = {
        r.id
        for r in db_session.scalars(
            select(DocumentRevision).where(
                DocumentRevision.status.in_(("ready", "active"))
            )
        )
    }
    assert second_ready - first_ready, (
        "expected a new revision after chunk config change"
    )


@pytest.mark.parametrize(
    "soft_delete", [False, True], ids=["deactivate", "soft-delete"]
)
def test_sync_does_not_stage_or_publish_retired_documents(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
    soft_delete: bool,
) -> None:
    settings = _settings(migrated_database)
    _binding(db_session)
    source = {
        "external_id": "retired.md",
        "title": "Synthetic handbook",
        "content": "# Synthetic handbook\n\nThe original marker is RETIRED_PROBE.\n",
    }

    def adapter(_binding: KnowledgeSourceBinding) -> FixtureRemoteAdapter:
        return FixtureRemoteAdapter.from_mapping(
            {"space_id": "demo-space", "complete": True, "documents": [source]}
        )

    sync = SyncService(db_session, settings, adapter_factory=adapter)
    sync.run_knowledge_base("default", job_id=None)
    db_session.commit()

    catalog = AdminCatalogService(db_session, settings)
    original = catalog.list_documents("default").items[0]
    retriever = build_default_pg_retriever(
        settings=settings, session_factory=session_factory
    )
    request = RetrievalRequest(question="RETIRED_PROBE", knowledge_base_id="default")
    assert {item.chunk.document_id for item in retriever.retrieve(request).items} == {
        original.id
    }
    if soft_delete:
        catalog.soft_delete_document(original.id)
    else:
        catalog.deactivate_document(original.id)
    db_session.commit()

    sync.run_knowledge_base("default", job_id=None)
    db_session.commit()
    source["content"] = "# Synthetic handbook\n\nUpdated marker RETIRED_PROBE.\n"
    sync.run_knowledge_base("default", job_id=None)
    db_session.commit()

    detail = catalog.get_document(original.id)
    assert detail.document.active_revision_id is None
    assert detail.document.retirement_status == (
        "soft_deleted" if soft_delete else "inactive"
    )
    assert [revision.id for revision in detail.revisions] == [
        original.active_revision_id
    ]
    assert retriever.retrieve(request).no_match
    assert [run.skip_count for run in sync.list_runs("default")[:2]] == [1, 1]


def test_missing_source_sweep_preserves_concurrent_soft_delete(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    settings = _settings(migrated_database)
    _binding(db_session)
    documents = [
        {
            "external_id": "removed.md",
            "title": "Removed",
            "content": "# Removed\n\nbody",
        }
    ]

    def adapter(_binding: KnowledgeSourceBinding) -> FixtureRemoteAdapter:
        return FixtureRemoteAdapter.from_mapping(
            {"space_id": "demo-space", "complete": True, "documents": documents}
        )

    sync = SyncService(db_session, settings, adapter_factory=adapter)
    sync.run_knowledge_base("default", job_id=None)
    db_session.commit()
    original = (
        AdminCatalogService(db_session, settings).list_documents("default").items[0]
    )
    db_session.expunge_all()
    documents.clear()

    def soft_delete() -> None:
        with session_factory.begin() as session:
            AdminCatalogService(session, settings).soft_delete_document(original.id)

    with ThreadPoolExecutor(max_workers=1) as worker:
        delete: Future[None] | None = None

        def after_read(_session: Session, row: object) -> None:
            nonlocal delete
            if (
                delete is None
                and isinstance(row, DocumentRevision)
                and row.id == original.active_revision_id
            ):
                delete = worker.submit(soft_delete)
                # A correct sweep may hold the shared lock until its commit.
                try:
                    delete.result(timeout=1)
                except TimeoutError:
                    pass

        event.listen(db_session, "loaded_as_persistent", after_read)
        try:
            sync.run_knowledge_base("default", job_id=None)
            db_session.commit()
        finally:
            event.remove(db_session, "loaded_as_persistent", after_read)
            db_session.rollback()
        assert delete is not None
        delete.result(timeout=5)

    with session_factory() as session:
        catalog = AdminCatalogService(session, settings)
        assert (
            catalog.get_document(original.id).document.retirement_status
            == "soft_deleted"
        )
        assert catalog.list_documents("default").total == 0
        assert catalog.get_knowledge_base("default").document_count == 0
