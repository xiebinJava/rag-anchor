"""Resume-then-fail must discard ready revisions staged on earlier pages."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.config import Settings
from rag_anchor.db.models import DocumentRevision, Job, KnowledgeSourceBinding, SyncRun
from rag_anchor.documents.models import SourceDocument
from rag_anchor.jobs.lease import JobLeaseLost
from rag_anchor.jobs.retry import PermanentJobError
from rag_anchor.sources.contracts import DocumentRef, Page
from rag_anchor.sources.remote import FIXTURE_SOURCE_TYPE
from rag_anchor.sync.checkpoint import pending_revision_ids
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


class _LeaseLostThenFailAdapter:
    """Page 1 commits; first page-2 call loses lease; resume then hard-fails."""

    def __init__(self) -> None:
        self._page2_calls = 0
        self._docs = {
            "page1.md": SourceDocument(
                source_type=FIXTURE_SOURCE_TYPE,
                external_id="page1.md",
                title="Page1",
                source_url="fixture://resume/page1.md",
                content="# Page1\n\nstaged before lease loss and must not publish\n",
                source_updated_at=None,
                metadata={"space_id": "resume-space"},
            ),
            "page2.md": SourceDocument(
                source_type=FIXTURE_SOURCE_TYPE,
                external_id="page2.md",
                title="Page2",
                source_url="fixture://resume/page2.md",
                content="# Page2\n\nstaged on resume then discarded\n",
                source_updated_at=None,
                metadata={"space_id": "resume-space"},
            ),
        }

    def list_document_refs(
        self,
        *,
        space_id: str,
        root_id: str | None,
        cursor: str | None,
    ) -> Page:
        del space_id, root_id
        if cursor is None:
            return Page(
                items=(
                    DocumentRef(
                        external_id="page1.md",
                        title="Page1",
                        source_url="fixture://resume/page1.md",
                    ),
                ),
                next_cursor="page-2",
                complete=False,
            )
        self._page2_calls += 1
        if self._page2_calls == 1:
            raise JobLeaseLost("simulated lease reclaim after page1")
        raise RuntimeError("simulated failure after checkpoint resume")

    def fetch_document(self, ref: DocumentRef) -> SourceDocument:
        return self._docs[ref.external_id]

    def content_fingerprint(self, doc: SourceDocument) -> str:
        from rag_anchor.documents.parsers import content_hash

        return content_hash(doc.content)


def test_resume_then_fail_discards_prior_page_ready_revisions(
    db_session: Session, migrated_database: Settings
) -> None:
    settings = _settings(migrated_database)
    binding = KnowledgeSourceBinding(
        id=str(uuid4()),
        knowledge_base_id="default",
        source_type=FIXTURE_SOURCE_TYPE,
        source_space_id="resume-space",
        source_root_id=None,
        enabled=True,
    )
    db_session.add(binding)
    db_session.commit()

    job = Job(
        id=str(uuid4()),
        kind="sync_knowledge_base",
        status="running",
        knowledge_base_id="default",
        document_id=None,
        attempt=1,
        max_attempts=3,
    )
    db_session.add(job)
    db_session.commit()
    job_id = job.id
    adapter = _LeaseLostThenFailAdapter()

    def factory(_binding: KnowledgeSourceBinding) -> _LeaseLostThenFailAdapter:
        return adapter

    service = SyncService(db_session, settings, adapter_factory=factory)

    with pytest.raises(JobLeaseLost, match="simulated lease reclaim"):
        service.run_knowledge_base("default", job_id=job_id)
    db_session.commit()

    run = db_session.scalars(select(SyncRun).where(SyncRun.job_id == job_id)).one()
    assert run.status == "running"
    pending_after_lease = pending_revision_ids(run.checkpoint_json)
    assert pending_after_lease, "page1 ready id must survive lease loss on checkpoint"
    ready_after_lease = list(
        db_session.scalars(
            select(DocumentRevision).where(DocumentRevision.status == "ready")
        )
    )
    assert {row.id for row in ready_after_lease} == set(pending_after_lease)

    with pytest.raises(RuntimeError, match="simulated failure after checkpoint resume"):
        service.run_knowledge_base("default", job_id=job_id)
    db_session.commit()

    run2 = db_session.scalars(select(SyncRun).where(SyncRun.job_id == job_id)).one()
    assert run2.id == run.id
    assert run2.status == "failed"
    assert pending_revision_ids(run2.checkpoint_json) == []
    ready_after_fail = list(
        db_session.scalars(
            select(DocumentRevision).where(DocumentRevision.status == "ready")
        )
    )
    assert ready_after_fail == []
    for revision_id in pending_after_lease:
        row = db_session.get(DocumentRevision, revision_id)
        assert row is not None
        assert row.status == "failed"


class _IncompleteFinalPageAdapter:
    def __init__(self) -> None:
        self._doc = SourceDocument(
            source_type=FIXTURE_SOURCE_TYPE,
            external_id="incomplete.md",
            title="Incomplete",
            source_url="fixture://incomplete/incomplete.md",
            content="# Incomplete\n\nmust not publish\n",
            source_updated_at=None,
            metadata={"space_id": "incomplete-space"},
        )

    def list_document_refs(
        self,
        *,
        space_id: str,
        root_id: str | None,
        cursor: str | None,
    ) -> Page:
        del space_id, root_id, cursor
        return Page(
            items=(
                DocumentRef(
                    external_id=self._doc.external_id,
                    title=self._doc.title,
                    source_url=self._doc.source_url,
                ),
            ),
            next_cursor=None,
            complete=False,
        )

    def fetch_document(self, ref: DocumentRef) -> SourceDocument:
        del ref
        return self._doc

    def content_fingerprint(self, doc: SourceDocument) -> str:
        from rag_anchor.documents.parsers import content_hash

        return content_hash(doc.content)


def test_incomplete_final_page_does_not_succeed_or_leave_ready(
    db_session: Session, migrated_database: Settings
) -> None:
    settings = _settings(migrated_database)
    binding = KnowledgeSourceBinding(
        id=str(uuid4()),
        knowledge_base_id="default",
        source_type=FIXTURE_SOURCE_TYPE,
        source_space_id="incomplete-space",
        source_root_id=None,
        enabled=True,
    )
    db_session.add(binding)
    db_session.commit()

    adapter = _IncompleteFinalPageAdapter()

    def factory(_binding: KnowledgeSourceBinding) -> _IncompleteFinalPageAdapter:
        return adapter

    with pytest.raises(PermanentJobError, match="incomplete sync sweep"):
        SyncService(db_session, settings, adapter_factory=factory).run_knowledge_base(
            "default", job_id=None
        )
    db_session.commit()

    run = db_session.scalars(select(SyncRun)).one()
    assert run.status == "failed"
    ready = list(
        db_session.scalars(
            select(DocumentRevision).where(DocumentRevision.status == "ready")
        )
    )
    assert ready == []
