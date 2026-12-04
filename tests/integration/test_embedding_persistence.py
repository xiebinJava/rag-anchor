"""Integration tests for embedding persistence and index publish."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.config import Settings
from rag_anchor.db.models import (
    ChunkEmbedding,
    Document,
    DocumentRevision,
    IndexVersion,
    KnowledgeBase,
)
from rag_anchor.db.repositories import SqlAlchemyDocumentRepository
from rag_anchor.documents.chunk_config import ChunkConfig
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.documents.models import SourceDocument
from rag_anchor.embeddings.fake import FakeEmbeddingProvider
from rag_anchor.embeddings.indexing import DefaultIndexingService
from rag_anchor.embeddings.provider import EmbeddingProviderError
from rag_anchor.jobs.service import JobService
from rag_anchor.jobs.worker import JobWorker
from rag_anchor.rag.db_retrieval import PgHybridRetriever
from rag_anchor.rag.retrieval_models import RetrievalRequest

pytestmark = pytest.mark.integration


def _source(content: str, external_id: str) -> SourceDocument:
    return SourceDocument(
        source_type="local_file",
        external_id=external_id,
        title=external_id,
        source_url=f"file://{external_id}",
        content=content,
        source_updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        metadata={"path": external_id},
    )


def _chunk_config() -> ChunkConfig:
    return ChunkConfig(
        target_tokens=64,
        overlap_tokens=8,
        min_tokens=4,
        max_tokens=120,
    )


def _settings_for(chunk_config: ChunkConfig, database_url: str) -> Settings:
    return Settings(
        database_url=database_url,
        default_knowledge_base_id="default",
        chunk_size=chunk_config.target_tokens,
        chunk_overlap=chunk_config.overlap_tokens,
        chunk_min_size=chunk_config.min_tokens,
        chunk_max_size=chunk_config.max_tokens,
        embedding_provider="fake",
        embedding_dimensions=8,
        embedding_model_key="fake-hash-v1",
        embedding_version="fake-v1",
        embedding_batch_size=4,
    )


def test_index_persists_embeddings_and_publishes(
    db_session: Session, migrated_database: Settings
) -> None:
    cfg = _chunk_config()
    settings = _settings_for(cfg, migrated_database.database_url)
    ingest = DefaultIngestionService.create(db_session, chunk_config=cfg)
    first = ingest.ingest(
        _source("# One\n\nAlpha body about databases.\n", "one.md"),
        "default",
    )
    second = ingest.ingest(
        _source("# Two\n\nBeta body about embeddings.\n", "two.md"),
        "default",
    )
    db_session.commit()
    assert first.status == "ready"
    assert second.status == "ready"

    provider = FakeEmbeddingProvider(dimensions=8)
    service = DefaultIndexingService.create(
        db_session, settings=settings, provider=provider, batch_size=2
    )
    result = service.build_index("default")
    db_session.commit()

    assert result.published is True
    assert result.document_count == 2
    assert result.chunk_count >= 2
    assert result.embedding_count == result.chunk_count
    assert result.embedding_version == "fake-v1"

    kb = db_session.get(KnowledgeBase, "default")
    assert kb is not None
    assert kb.active_index_version_id == result.index_version_id
    index = db_session.get(IndexVersion, result.index_version_id)
    assert index is not None
    assert index.status == "active"
    assert index.model_key == "fake-hash-v1"
    assert index.chunk_config_hash == cfg.stable_hash()

    for document_id in (first.document_id, second.document_id):
        document = db_session.get(Document, document_id)
        assert document is not None
        assert document.active_revision_id is not None
        revision = db_session.get(DocumentRevision, document.active_revision_id)
        assert revision is not None
        assert revision.status == "active"

    embeddings = db_session.scalars(
        select(ChunkEmbedding).where(
            ChunkEmbedding.index_version_id == result.index_version_id
        )
    ).all()
    assert len(embeddings) == result.embedding_count
    assert all(row.dimensions == 8 for row in embeddings)
    assert all(row.embedding_version == "fake-v1" for row in embeddings)
    assert all(len(row.vector) == 8 for row in embeddings)


def test_openai_embeddings_publish_and_recall_with_3072_dimensions(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _chunk_config()
    settings = replace(
        _settings_for(cfg, migrated_database.database_url),
        embedding_provider="openai",
        embedding_endpoint="https://example.invalid/v1/embeddings",
        embedding_token="fixture-embedding-access",
        embedding_model_key="text-embedding-3-large",
        embedding_version="openai-3072-v1",
        embedding_dimensions=3072,
    )
    ingest = DefaultIngestionService.create(db_session, chunk_config=cfg)
    target = ingest.ingest(
        _source("# 采购审批\n\nPROCUREMENT6412 由供应链合规组审批。\n", "policy.md"),
        "default",
    )
    ingest.ingest(_source("# 报销\n\n费用报销流程。\n", "expense.md"), "default")
    job = JobService(db_session).enqueue_reindex_knowledge_base("default")
    db_session.commit()

    def endpoint(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["model"] == "text-embedding-3-large"
        assert payload["dimensions"] == 3072
        matches = [("PROCUREMENT6412" in text) for text in payload["input"]]
        return httpx.Response(
            200,
            json={
                "model": "text-embedding-3-large",
                "data": [
                    {
                        "index": index,
                        "embedding": ([1.0, 0.0] if match else [0.0, 1.0])
                        + [0.0] * 3070,
                    }
                    for index, match in enumerate(matches)
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(endpoint)) as client:

        def test_client(**_kwargs: object) -> httpx.Client:
            return client

        monkeypatch.setattr(httpx, "Client", test_client)
        assert JobWorker(session_factory, settings, "openai-fixture").run_once()
        with session_factory() as session:
            assert JobService(session).get(job.id).status == "succeeded"
        result = PgHybridRetriever(session_factory, settings).retrieve(
            RetrievalRequest(
                question="PROCUREMENT6412 找谁审批？",
                knowledge_base_id="default",
                top_k=1,
            )
        )
    assert len(result.items) == 1
    assert result.items[0].chunk.document_id == target.document_id
    assert "供应链合规组" in result.items[0].chunk.text


def test_repeat_build_creates_new_index_and_isolates_versions(
    db_session: Session, migrated_database: Settings
) -> None:
    cfg = _chunk_config()
    settings = _settings_for(cfg, migrated_database.database_url)
    ingest = DefaultIngestionService.create(db_session, chunk_config=cfg)
    ingest.ingest(_source("# Doc\n\nBody one.\n", "doc.md"), "default")
    db_session.commit()

    provider = FakeEmbeddingProvider(dimensions=8)
    service = DefaultIndexingService.create(
        db_session, settings=settings, provider=provider
    )
    first = service.build_index("default")
    db_session.commit()
    assert first.published is True

    # Stage a replacement ready revision for the same document.
    ingest.ingest(_source("# Doc\n\nBody two changed content.\n", "doc.md"), "default")
    db_session.commit()

    second = service.build_index("default")
    db_session.commit()
    assert second.published is True
    assert second.index_version_id != first.index_version_id

    old = db_session.get(IndexVersion, first.index_version_id)
    new = db_session.get(IndexVersion, second.index_version_id)
    assert old is not None and old.status == "inactive"
    assert new is not None and new.status == "active"

    kb = db_session.get(KnowledgeBase, "default")
    assert kb is not None
    assert kb.active_index_version_id == second.index_version_id

    # Old embeddings remain under the old index_version_id (isolated rebuild).
    old_count = len(
        db_session.scalars(
            select(ChunkEmbedding).where(
                ChunkEmbedding.index_version_id == first.index_version_id
            )
        ).all()
    )
    new_count = len(
        db_session.scalars(
            select(ChunkEmbedding).where(
                ChunkEmbedding.index_version_id == second.index_version_id
            )
        ).all()
    )
    assert old_count == first.embedding_count
    assert new_count == second.embedding_count


def test_provider_failure_leaves_prior_active_index(
    db_session: Session, migrated_database: Settings
) -> None:
    cfg = _chunk_config()
    settings = _settings_for(cfg, migrated_database.database_url)
    ingest = DefaultIngestionService.create(db_session, chunk_config=cfg)
    staged = ingest.ingest(_source("# Doc\n\nStable body.\n", "stable.md"), "default")
    db_session.commit()

    ok_provider = FakeEmbeddingProvider(dimensions=8)
    service = DefaultIndexingService.create(
        db_session, settings=settings, provider=ok_provider
    )
    published = service.build_index("default")
    db_session.commit()
    assert published.published is True

    # New ready revision, then fail embedding.
    ingest.ingest(
        _source("# Doc\n\nChanged body that should not publish.\n", "stable.md"),
        "default",
    )
    db_session.commit()
    repo = SqlAlchemyDocumentRepository(db_session)
    snapshot = repo.list_snapshot_revisions("default")
    ready_ids = [item.id for item in snapshot if item.status == "ready"]
    assert ready_ids

    class BoomProvider:
        model_key = "boom"
        dimensions = 8
        embedding_version = "boom-v1"

        def embed_documents(self, texts):  # type: ignore[no-untyped-def]
            raise EmbeddingProviderError("network denied")

        def embed_query(self, text: str):  # type: ignore[no-untyped-def]
            raise EmbeddingProviderError("network denied")

    failing = DefaultIndexingService.create(
        db_session,
        settings=settings,
        provider=BoomProvider(),  # type: ignore[arg-type]
    )
    with pytest.raises(EmbeddingProviderError, match="network denied"):
        failing.build_index("default")
    db_session.commit()

    kb = db_session.get(KnowledgeBase, "default")
    assert kb is not None
    assert kb.active_index_version_id == published.index_version_id
    still_active = db_session.get(IndexVersion, published.index_version_id)
    assert still_active is not None
    assert still_active.status == "active"

    document = db_session.get(Document, staged.document_id)
    assert document is not None
    assert document.active_revision_id == staged.revision_id
    active_revision = db_session.get(DocumentRevision, staged.revision_id)
    assert active_revision is not None
    assert active_revision.status == "active"

    for ready_id in ready_ids:
        ready_revision = db_session.get(DocumentRevision, ready_id)
        assert ready_revision is not None
        assert ready_revision.status == "ready"

    failed_indexes = db_session.scalars(
        select(IndexVersion).where(IndexVersion.status == "failed")
    ).all()
    assert len(failed_indexes) >= 1


def test_rebuild_same_provider_still_new_index_version(
    db_session: Session, migrated_database: Settings
) -> None:
    cfg = _chunk_config()
    settings = _settings_for(cfg, migrated_database.database_url)
    ingest = DefaultIngestionService.create(db_session, chunk_config=cfg)
    ingest.ingest(_source("# Only\n\nContent.\n", "only.md"), "default")
    db_session.commit()
    service = DefaultIndexingService.create(
        db_session,
        settings=settings,
        provider=FakeEmbeddingProvider(dimensions=8),
    )
    a = service.build_index("default")
    db_session.commit()
    # No new ready revisions — rebuild from current actives still gets a new id.
    b = service.build_index("default")
    db_session.commit()
    assert a.index_version_id != b.index_version_id
    assert b.published is True
