"""Vector store integration tests for exact pgvector search."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.orm import Session

from rag_anchor.db.models import (
    Chunk,
    Document,
    DocumentRevision,
    IndexVersion,
    KnowledgeBase,
)
from rag_anchor.db.repositories import (
    DocumentRecord,
    RevisionRecord,
    SqlAlchemyDocumentRepository,
)
from rag_anchor.rag.vector_store import (
    EmbeddingRecord,
    PgVectorStore,
    VectorSearchRequest,
)

pytestmark = pytest.mark.integration


def _seed_active_document(
    session: Session,
    *,
    document_id: str = "doc-1",
    revision_id: str = "rev-1",
    chunk_id: str = "chunk-1",
    text: str = "hello vector world",
    position: int = 0,
) -> None:
    session.add(
        Document(
            id=document_id,
            knowledge_base_id="default",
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
            status="active",
        )
    )
    session.flush()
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
    model_key: str = "fake-embed",
    embedding_version: str = "v1",
) -> IndexVersion:
    index_version = IndexVersion(
        id=index_version_id,
        knowledge_base_id="default",
        embedding_version=embedding_version,
        model_key=model_key,
        chunk_config_hash="chunk-cfg-v1",
        status=status,
    )
    session.add(index_version)
    session.flush()
    return index_version


def test_repository_upsert_and_active_revision_roundtrip(db_session: Session) -> None:
    repo = SqlAlchemyDocumentRepository(db_session)
    document = repo.upsert_document(
        DocumentRecord(
            id="doc-repo-1",
            knowledge_base_id="default",
            source_type="local",
            external_id="repo.md",
            title="Repo Doc",
            source_url="file://repo.md",
            active_revision_id=None,
        )
    )
    revision = repo.create_revision(
        RevisionRecord(
            id="rev-repo-1",
            document_id=document.id,
            content_hash="abc",
            chunk_config_hash="cfg",
            status="ready",
        )
    )
    assert revision.status == "ready"
    assert repo.get_active_revision(document.id) is None

    index = _create_index_version(
        db_session, index_version_id="idx-repo-1", status="building"
    )
    repo.publish_index("default", index.id, (revision.id,))
    db_session.commit()

    active = repo.get_active_revision(document.id)
    assert active is not None
    assert active.id == revision.id
    assert active.status == "active"
    knowledge_base = db_session.get(KnowledgeBase, "default")
    assert knowledge_base is not None
    assert knowledge_base.active_index_version_id == index.id
    published = db_session.get(IndexVersion, index.id)
    assert published is not None
    assert published.status == "active"


def test_publish_index_rejects_stale_snapshot(db_session: Session) -> None:
    repo = SqlAlchemyDocumentRepository(db_session)
    first = _create_index_version(
        db_session, index_version_id="idx-current", status="active"
    )
    newer = _create_index_version(
        db_session, index_version_id="idx-newer", status="active"
    )
    candidate = _create_index_version(
        db_session, index_version_id="idx-candidate", status="building"
    )
    knowledge_base = db_session.get(KnowledgeBase, "default")
    assert knowledge_base is not None
    knowledge_base.active_index_version_id = newer.id
    db_session.flush()

    with pytest.raises(ValueError, match="stale index snapshot"):
        repo.publish_index(
            "default",
            candidate.id,
            (),
            expected_active_index_version_id=first.id,
            require_current=True,
        )


def test_vector_search_orders_by_exact_similarity_and_respects_top_k(
    db_session: Session,
) -> None:
    _seed_active_document(
        db_session,
        document_id="doc-a",
        revision_id="rev-a",
        chunk_id="chunk-a",
        text="alpha",
    )
    _seed_active_document(
        db_session,
        document_id="doc-b",
        revision_id="rev-b",
        chunk_id="chunk-b",
        text="beta",
    )
    index = _create_index_version(db_session, index_version_id="idx-1", status="active")
    kb = db_session.get(KnowledgeBase, "default")
    assert kb is not None
    kb.active_index_version_id = index.id

    store = PgVectorStore(db_session)
    store.upsert_embeddings(
        [
            EmbeddingRecord(
                chunk_id="chunk-a",
                index_version_id=index.id,
                embedding_version="v1",
                model_key="fake-embed",
                dimensions=3,
                vector=(1.0, 0.0, 0.0),
            ),
            EmbeddingRecord(
                chunk_id="chunk-b",
                index_version_id=index.id,
                embedding_version="v1",
                model_key="fake-embed",
                dimensions=3,
                vector=(0.0, 1.0, 0.0),
            ),
        ]
    )
    db_session.commit()

    results = store.search(
        VectorSearchRequest(
            query_vector=(1.0, 0.0, 0.0),
            knowledge_base_id="default",
            index_version_id=index.id,
            top_k=1,
            candidate_k=10,
        )
    )
    assert len(results) == 1
    assert results[0].chunk.chunk_id == "chunk-a"


def test_vector_search_filters_by_document_ids(db_session: Session) -> None:
    _seed_active_document(
        db_session, document_id="doc-a", revision_id="rev-a", chunk_id="chunk-a"
    )
    _seed_active_document(
        db_session, document_id="doc-b", revision_id="rev-b", chunk_id="chunk-b"
    )
    index = _create_index_version(db_session, index_version_id="idx-2", status="active")
    kb = db_session.get(KnowledgeBase, "default")
    assert kb is not None
    kb.active_index_version_id = index.id
    store = PgVectorStore(db_session)
    store.upsert_embeddings(
        [
            EmbeddingRecord(
                chunk_id="chunk-a",
                index_version_id=index.id,
                embedding_version="v1",
                model_key="fake-embed",
                dimensions=3,
                vector=(1.0, 0.0, 0.0),
            ),
            EmbeddingRecord(
                chunk_id="chunk-b",
                index_version_id=index.id,
                embedding_version="v1",
                model_key="fake-embed",
                dimensions=3,
                vector=(0.9, 0.1, 0.0),
            ),
        ]
    )
    db_session.commit()

    results = store.search(
        VectorSearchRequest(
            query_vector=(1.0, 0.0, 0.0),
            knowledge_base_id="default",
            index_version_id=index.id,
            top_k=1,
            candidate_k=1,
            document_ids=("doc-b",),
        )
    )
    assert [item.chunk.chunk_id for item in results] == ["chunk-b"]


def test_vector_search_excludes_building_and_failed_when_active_only(
    db_session: Session,
) -> None:
    _seed_active_document(db_session)
    building = _create_index_version(
        db_session, index_version_id="idx-building", status="building"
    )
    failed = _create_index_version(
        db_session, index_version_id="idx-failed", status="failed"
    )
    active = _create_index_version(
        db_session, index_version_id="idx-active", status="active"
    )
    kb = db_session.get(KnowledgeBase, "default")
    assert kb is not None
    kb.active_index_version_id = active.id

    store = PgVectorStore(db_session)
    for index in (building, failed, active):
        store.upsert_embeddings(
            [
                EmbeddingRecord(
                    chunk_id="chunk-1",
                    index_version_id=index.id,
                    embedding_version="v1",
                    model_key="fake-embed",
                    dimensions=3,
                    vector=(1.0, 0.0, 0.0),
                )
            ]
        )
    db_session.commit()

    assert (
        store.search(
            VectorSearchRequest(
                query_vector=(1.0, 0.0, 0.0),
                knowledge_base_id="default",
                index_version_id=building.id,
                top_k=5,
                candidate_k=5,
                active_only=True,
            )
        )
        == ()
    )
    assert (
        store.search(
            VectorSearchRequest(
                query_vector=(1.0, 0.0, 0.0),
                knowledge_base_id="default",
                index_version_id=failed.id,
                top_k=5,
                candidate_k=5,
                active_only=True,
            )
        )
        == ()
    )
    active_results = store.search(
        VectorSearchRequest(
            query_vector=(1.0, 0.0, 0.0),
            knowledge_base_id="default",
            index_version_id=active.id,
            top_k=5,
            candidate_k=5,
            active_only=True,
        )
    )
    assert [item.chunk.chunk_id for item in active_results] == ["chunk-1"]


def test_vector_search_scopes_to_requested_index_version(db_session: Session) -> None:
    _seed_active_document(
        db_session, chunk_id="chunk-old", text="old", revision_id="rev-old"
    )
    index_old = _create_index_version(
        db_session, index_version_id="idx-old", status="inactive"
    )
    index_new = _create_index_version(
        db_session, index_version_id="idx-new", status="active"
    )
    kb = db_session.get(KnowledgeBase, "default")
    assert kb is not None
    kb.active_index_version_id = index_new.id

    # Add a second chunk only in the new index.
    session_chunk = Chunk(
        id="chunk-new",
        revision_id="rev-old",
        position=1,
        text="new",
        token_count=1,
        metadata_json={},
    )
    db_session.add(session_chunk)
    store = PgVectorStore(db_session)
    store.upsert_embeddings(
        [
            EmbeddingRecord(
                chunk_id="chunk-old",
                index_version_id=index_old.id,
                embedding_version="v1",
                model_key="fake-embed",
                dimensions=3,
                vector=(1.0, 0.0, 0.0),
            ),
            EmbeddingRecord(
                chunk_id="chunk-new",
                index_version_id=index_new.id,
                embedding_version="v1",
                model_key="fake-embed",
                dimensions=3,
                vector=(1.0, 0.0, 0.0),
            ),
        ]
    )
    db_session.commit()

    results = store.search(
        VectorSearchRequest(
            query_vector=(1.0, 0.0, 0.0),
            knowledge_base_id="default",
            index_version_id=index_new.id,
            top_k=5,
            candidate_k=5,
            active_only=True,
        )
    )
    assert [item.chunk.chunk_id for item in results] == ["chunk-new"]


def test_vector_search_requires_model_and_version_consistency(
    db_session: Session,
) -> None:
    _seed_active_document(db_session)
    index = _create_index_version(
        db_session,
        index_version_id="idx-model",
        status="active",
        model_key="fake-embed",
        embedding_version="v1",
    )
    kb = db_session.get(KnowledgeBase, "default")
    assert kb is not None
    kb.active_index_version_id = index.id

    # Bypass store validation to insert inconsistent embedding metadata.
    from rag_anchor.db.models import ChunkEmbedding

    db_session.add(
        ChunkEmbedding(
            id=str(uuid.uuid4()),
            chunk_id="chunk-1",
            index_version_id=index.id,
            embedding_version="v-other",
            model_key="other-model",
            dimensions=3,
            vector=[1.0, 0.0, 0.0],
        )
    )
    db_session.commit()

    results = PgVectorStore(db_session).search(
        VectorSearchRequest(
            query_vector=(1.0, 0.0, 0.0),
            knowledge_base_id="default",
            index_version_id=index.id,
            top_k=5,
            candidate_k=5,
            active_only=True,
        )
    )
    assert results == ()


def test_list_snapshot_revisions_prefers_ready_then_active(db_session: Session) -> None:
    repo = SqlAlchemyDocumentRepository(db_session)
    repo.upsert_document(
        DocumentRecord(
            id="doc-snap",
            knowledge_base_id="default",
            source_type="local",
            external_id="snap.md",
            title="Snap",
            source_url="file://snap.md",
            active_revision_id=None,
        )
    )
    active = repo.create_revision(
        RevisionRecord(
            id="rev-active",
            document_id="doc-snap",
            content_hash="h1",
            chunk_config_hash="cfg",
            status="active",
        )
    )
    document = db_session.get(Document, "doc-snap")
    assert document is not None
    document.active_revision_id = active.id
    ready = repo.create_revision(
        RevisionRecord(
            id="rev-ready",
            document_id="doc-snap",
            content_hash="h2",
            chunk_config_hash="cfg",
            status="ready",
        )
    )
    db_session.commit()

    snapshot = repo.list_snapshot_revisions("default")
    assert [item.id for item in snapshot] == [ready.id]
