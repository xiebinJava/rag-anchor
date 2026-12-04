"""Integration scope tests for pgvector-backed vector retrieval."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from rag_anchor.db.models import (
    Chunk,
    Document,
    DocumentRevision,
    IndexVersion,
    KnowledgeBase,
)
from rag_anchor.rag.retrieval_models import RetrievalRequest
from rag_anchor.rag.vector_retrieval import VectorRetriever
from rag_anchor.rag.vector_store import EmbeddingRecord, PgVectorStore

pytestmark = pytest.mark.integration


class _StaticEmbedder:
    def __init__(self, vector: tuple[float, ...]) -> None:
        self._vector = vector

    def embed_query(self, text: str) -> list[float]:
        del text
        return list(self._vector)


def _seed_active_document(
    session: Session,
    *,
    knowledge_base_id: str = "default",
    document_id: str,
    revision_id: str,
    chunk_id: str,
    text: str,
    position: int = 0,
    revision_status: str = "active",
) -> None:
    if session.get(Document, document_id) is None:
        session.add(
            Document(
                id=document_id,
                knowledge_base_id=knowledge_base_id,
                source_type="local",
                external_id=f"{document_id}.md",
                title=f"Title {document_id}",
                source_url=f"file://{document_id}.md",
                active_revision_id=None,
            )
        )
        session.flush()
    session.add(
        DocumentRevision(
            id=revision_id,
            document_id=document_id,
            content_hash=f"hash-{revision_id}",
            chunk_config_hash="chunk-cfg-v1",
            status=revision_status,
        )
    )
    session.flush()
    if revision_status == "active":
        document = session.get(Document, document_id)
        assert document is not None
        document.active_revision_id = revision_id
    session.add(
        Chunk(
            id=chunk_id,
            revision_id=revision_id,
            position=position,
            text=text,
            token_count=len(text.split()),
            metadata_json={},
        )
    )
    session.flush()


def _create_index_version(
    session: Session,
    *,
    index_version_id: str,
    status: str,
    knowledge_base_id: str = "default",
) -> IndexVersion:
    index_version = IndexVersion(
        id=index_version_id,
        knowledge_base_id=knowledge_base_id,
        embedding_version="v1",
        model_key="fake-embed",
        chunk_config_hash="chunk-cfg-v1",
        status=status,
    )
    session.add(index_version)
    session.flush()
    return index_version


def test_retrieval_scope_filters_kb_document_active_revision_and_embedding(
    db_session: Session,
) -> None:
    _seed_active_document(
        db_session,
        document_id="doc-a",
        revision_id="rev-a",
        chunk_id="chunk-a",
        text="alpha in default kb",
        position=0,
    )
    _seed_active_document(
        db_session,
        document_id="doc-b",
        revision_id="rev-b",
        chunk_id="chunk-b",
        text="beta in default kb",
        position=0,
    )
    # Inactive revision chunk should never surface when active_only=True.
    _seed_active_document(
        db_session,
        document_id="doc-a",
        revision_id="rev-a-old",
        chunk_id="chunk-a-old",
        text="stale revision",
        position=1,
        revision_status="inactive",
    )

    # Second knowledge base with its own active index.
    db_session.add(
        KnowledgeBase(id="other", name="Other", active_index_version_id=None)
    )
    session_flush = db_session.flush
    session_flush()
    _seed_active_document(
        db_session,
        knowledge_base_id="other",
        document_id="doc-other",
        revision_id="rev-other",
        chunk_id="chunk-other",
        text="other kb",
    )

    index = _create_index_version(
        db_session, index_version_id="idx-default", status="active"
    )
    other_index = _create_index_version(
        db_session,
        index_version_id="idx-other",
        status="active",
        knowledge_base_id="other",
    )
    building = _create_index_version(
        db_session, index_version_id="idx-building", status="building"
    )

    kb = db_session.get(KnowledgeBase, "default")
    assert kb is not None
    kb.active_index_version_id = index.id
    other_kb = db_session.get(KnowledgeBase, "other")
    assert other_kb is not None
    other_kb.active_index_version_id = other_index.id

    store = PgVectorStore(db_session)
    vectors = {
        "chunk-a": (1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
        "chunk-b": (0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
        "chunk-a-old": (0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0),
        "chunk-other": (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0),
    }
    for chunk_id, index_id in (
        ("chunk-a", index.id),
        ("chunk-b", index.id),
        ("chunk-a-old", index.id),
        ("chunk-other", other_index.id),
        ("chunk-a", building.id),
    ):
        store.upsert_embeddings(
            [
                EmbeddingRecord(
                    chunk_id=chunk_id,
                    index_version_id=index_id,
                    embedding_version="v1",
                    model_key="fake-embed",
                    dimensions=8,
                    vector=vectors[chunk_id],
                )
            ]
        )
    db_session.commit()

    query_toward_a = _StaticEmbedder((1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
    retriever = VectorRetriever(
        vector_store=store,
        embedder=query_toward_a,
        knowledge_base_id="default",
        index_version_id=index.id,
    )

    # KB filter: other-kb chunk excluded.
    kb_result = retriever.retrieve(
        RetrievalRequest(question="alpha in default kb", top_k=5)
    )
    assert "chunk-other" not in [item.chunk.chunk_id for item in kb_result.items]
    assert "chunk-a-old" not in [item.chunk.chunk_id for item in kb_result.items]

    # Document filter.
    doc_result = retriever.retrieve(
        RetrievalRequest(
            question="alpha in default kb",
            top_k=5,
            document_ids=("doc-b",),
        )
    )
    assert [item.chunk.chunk_id for item in doc_result.items] == ["chunk-b"]

    # Active embedding / index: building index returns empty when active_only.
    building_retriever = VectorRetriever(
        vector_store=store,
        embedder=query_toward_a,
        knowledge_base_id="default",
        index_version_id=building.id,
    )
    building_result = building_retriever.retrieve(
        RetrievalRequest(question="alpha in default kb", top_k=5, active_only=True)
    )
    assert building_result.no_match
    assert building_result.items == ()

    # top_k + identity fields.
    top = retriever.retrieve(RetrievalRequest(question="alpha in default kb", top_k=1))
    assert len(top.items) == 1
    assert top.items[0].chunk.chunk_id == "chunk-a"
    assert top.items[0].chunk.revision_id == "rev-a"
    assert top.items[0].chunk.document_id == "doc-a"
    assert isinstance(top.items[0].score, float)

    # Empty question tokens still embed; nonsense text → may return neighbors,
    # but document filter on unknown id yields empty.
    empty = retriever.retrieve(
        RetrievalRequest(
            question="zzzz-no-such-doc-filter",
            top_k=3,
            document_ids=("missing-doc",),
        )
    )
    assert empty.no_match
    assert empty.items == ()
