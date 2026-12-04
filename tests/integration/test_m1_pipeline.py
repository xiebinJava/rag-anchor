"""M1 end-to-end gate: ingest → fake embed → publish → ASGI query."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.app import create_app
from rag_anchor.config import Settings
from rag_anchor.db.models import Document, DocumentRevision, KnowledgeBase
from rag_anchor.db.repositories import SqlAlchemyDocumentRepository
from rag_anchor.documents.chunk_config import ChunkConfig
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.documents.models import SourceDocument
from rag_anchor.embeddings.fake import FakeEmbeddingProvider
from rag_anchor.embeddings.indexing import DefaultIndexingService
from rag_anchor.generation.fake import FakeAnswerGenerator
from rag_anchor.rag.keyword_retrieval import KeywordRetriever
from rag_anchor.rag.models import Chunk as DomainChunk
from rag_anchor.rag.models import Document as MemoryDocument
from rag_anchor.rag.query import QueryService
from rag_anchor.rag.vector_store import PgVectorStore, VectorSearchRequest
from rag_anchor.sources.local_files import LocalFileSource

pytestmark = pytest.mark.integration


class ResponseLike(Protocol):
    status_code: int

    def json(self) -> Any: ...


class ClientLike(Protocol):
    def post(self, url: str, json: dict[str, Any]) -> ResponseLike: ...


class _EmptySource:
    """KnowledgeSource stub when a Retriever is injected."""

    def load_documents(self) -> tuple[MemoryDocument, ...]:
        return ()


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
        answer_provider="fake",
    )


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


def _load_active_domain_chunks(
    session: Session, knowledge_base_id: str
) -> tuple[DomainChunk, ...]:
    """Load chunks from document.active_revision_id only (ignore ready staging)."""

    repository = SqlAlchemyDocumentRepository(session)
    documents = session.scalars(
        select(Document).where(Document.knowledge_base_id == knowledge_base_id)
    ).all()
    chunks: list[DomainChunk] = []
    for document in documents:
        if document.active_revision_id is None:
            continue
        revision = session.get(DocumentRevision, document.active_revision_id)
        if revision is None or revision.status != "active":
            continue
        for record in repository.list_chunks(revision.id):
            chunks.append(
                DomainChunk(
                    chunk_id=record.id,
                    document_id=document.id,
                    title=document.title,
                    source_url=document.source_url,
                    text=record.text,
                    position=record.position,
                    revision_id=revision.id,
                )
            )
    return tuple(chunks)


def _build_query_service(
    session: Session,
    *,
    knowledge_base_id: str,
) -> QueryService:
    # Fake hash embeddings are not semantic; ASGI answer/no-answer assertions
    # use active-scoped keyword retrieval. Vector publish/scope is checked
    # separately against PgVectorStore.
    keyword = KeywordRetriever(_load_active_domain_chunks(session, knowledge_base_id))
    return QueryService(
        _EmptySource(),
        retriever=keyword,
        answer_generator=FakeAnswerGenerator(),
        default_knowledge_base_id=knowledge_base_id,
    )


def test_m1_pipeline_ingest_embed_publish_query_via_asgi(
    db_session: Session, migrated_database: Settings, tmp_path: Path
) -> None:
    """Synthetic docs → ingest → fake embed → publish → ASGI query assertions."""

    cfg = _chunk_config()
    settings = _settings_for(cfg, migrated_database.database_url)
    knowledge_root = tmp_path / "knowledge"
    knowledge_root.mkdir()
    alpha_path = knowledge_root / "alpha-protocol.md"
    beta_path = knowledge_root / "beta-notes.md"
    alpha_path.write_text(
        "# Alpha Protocol\n\n"
        "The alpha protocol stores retrieval evidence inside PostgreSQL with "
        "pgvector for grounded answers.\n",
        encoding="utf-8",
    )
    beta_path.write_text(
        "# Beta Notes\n\n"
        "Beta notes describe unrelated gardening tips for synthetic fixtures.\n",
        encoding="utf-8",
    )

    local_docs = LocalFileSource(root=knowledge_root).load_documents()
    assert {document.external_id for document in local_docs} == {
        "alpha-protocol.md",
        "beta-notes.md",
    }

    ingest = DefaultIngestionService.create(db_session, chunk_config=cfg)
    staged = [
        ingest.ingest(
            _source(path.read_text(encoding="utf-8"), path.name),
            "default",
        )
        for path in (alpha_path, beta_path)
    ]
    db_session.commit()
    assert all(result.status == "ready" for result in staged)

    provider = FakeEmbeddingProvider(dimensions=8)
    indexing = DefaultIndexingService.create(
        db_session, settings=settings, provider=provider, batch_size=2
    )
    published = indexing.build_index("default")
    db_session.commit()
    assert published.published is True
    assert published.document_count == 2
    assert published.embedding_count == published.chunk_count
    assert published.chunk_count >= 2

    kb = db_session.get(KnowledgeBase, "default")
    assert kb is not None
    assert kb.active_index_version_id == published.index_version_id

    active_docs = list(db_session.scalars(select(Document)).all())
    assert {document.external_id for document in active_docs} == {
        "alpha-protocol.md",
        "beta-notes.md",
    }
    for document in active_docs:
        assert document.active_revision_id is not None
        revision = db_session.get(DocumentRevision, document.active_revision_id)
        assert revision is not None
        assert revision.status == "active"

    alpha_document = next(
        document
        for document in active_docs
        if document.external_id == "alpha-protocol.md"
    )
    prior_active = alpha_document.active_revision_id
    newer = ingest.ingest(
        _source(
            "# Alpha Protocol\n\n"
            "Replacement ready revision with unique token ZXSHADOW99 "
            "must remain invisible until the next publish.\n",
            "alpha-protocol.md",
        ),
        "default",
    )
    db_session.commit()
    assert newer.status == "ready"
    assert newer.revision_id != prior_active
    still_active = db_session.get(Document, alpha_document.id)
    assert still_active is not None
    assert still_active.active_revision_id == prior_active

    # Vector path: published active index returns active alpha, not staged ready.
    store = PgVectorStore(db_session)
    alpha_active_chunks = [
        chunk
        for chunk in _load_active_domain_chunks(db_session, "default")
        if chunk.document_id == alpha_document.id
    ]
    assert alpha_active_chunks
    probe_vector = tuple(provider.embed_documents([alpha_active_chunks[0].text])[0])
    vector_hits = store.search(
        VectorSearchRequest(
            query_vector=probe_vector,
            knowledge_base_id="default",
            index_version_id=published.index_version_id,
            top_k=5,
            candidate_k=20,
            active_only=True,
        )
    )
    assert vector_hits
    assert all("ZXSHADOW99" not in item.chunk.text for item in vector_hits)
    alpha_hits = [
        item for item in vector_hits if item.chunk.document_id == alpha_document.id
    ]
    assert alpha_hits
    assert all(item.chunk.revision_id == prior_active for item in alpha_hits)

    service = _build_query_service(db_session, knowledge_base_id="default")
    client = cast(ClientLike, TestClient(create_app(query_service=service)))

    answer_response = client.post(
        "/api/v1/query",
        json={"question": "How does the alpha protocol store retrieval evidence?"},
    )
    assert answer_response.status_code == 200
    answer_payload = cast(dict[str, Any], answer_response.json())
    assert answer_payload["code"] == 10000
    assert answer_payload["data"]["no_answer"] is False
    assert answer_payload["data"]["answer"]
    assert "PostgreSQL" in answer_payload["data"]["answer"]
    citations = answer_payload["data"]["citations"]
    assert len(citations) >= 1
    assert citations[0]["chunk_id"]
    assert citations[0]["document_id"] == alpha_document.id
    assert "ZXSHADOW99" not in (answer_payload["data"]["answer"] or "")

    no_answer_response = client.post(
        "/api/v1/query",
        json={"question": "What is the launch code for the moon base?"},
    )
    assert no_answer_response.status_code == 200
    no_answer_payload = cast(dict[str, Any], no_answer_response.json())
    assert no_answer_payload["data"] == {
        "answer": None,
        "citations": [],
        "no_answer": True,
    }

    scope_response = client.post(
        "/api/v1/query",
        json={"question": "ZXSHADOW99 replacement ready revision"},
    )
    assert scope_response.status_code == 200
    scope_payload = cast(dict[str, Any], scope_response.json())
    assert scope_payload["data"]["no_answer"] is True
    assert scope_payload["data"]["answer"] is None
    assert scope_payload["data"]["citations"] == []
