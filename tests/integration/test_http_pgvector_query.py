"""Real HTTP ASGI → PostgreSQL → pgvector query path (no memory fixture retriever)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol, cast

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import create_app
from rag_anchor.config import Settings
from rag_anchor.db.models import (
    Chunk,
    Document,
    DocumentRevision,
    IndexVersion,
    KnowledgeBase,
)
from rag_anchor.db.session import session_scope
from rag_anchor.documents.chunk_config import ChunkConfig
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.documents.models import SourceDocument
from rag_anchor.embeddings.fake import FakeEmbeddingProvider
from rag_anchor.embeddings.indexing import DefaultIndexingService
from rag_anchor.embeddings.provider import EmbeddingProviderError
from rag_anchor.rag.readiness import clear_ready_cache

pytestmark = pytest.mark.integration


class ResponseLike(Protocol):
    status_code: int

    def json(self) -> Any: ...


class ClientLike(Protocol):
    def post(self, url: str, json: dict[str, Any]) -> ResponseLike: ...

    def get(self, url: str) -> ResponseLike: ...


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
        ready_check_ttl_seconds=0,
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


def test_http_query_uses_postgres_pgvector_not_fixtures(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    clear_ready_cache()
    cfg = _chunk_config()
    settings = _settings_for(cfg, migrated_database.database_url)
    ingest = DefaultIngestionService.create(db_session, chunk_config=cfg)
    ingest.ingest(
        _source(
            "# Alpha Protocol\n\n"
            "Alpha protocol stores retrieval evidence in PostgreSQL with pgvector.\n",
            "alpha-protocol.md",
        ),
        "default",
    )
    db_session.commit()
    indexing = DefaultIndexingService.create(
        db_session,
        settings=settings,
        provider=FakeEmbeddingProvider(dimensions=8),
    )
    published = indexing.build_index("default")
    db_session.commit()
    assert published.published is True

    app = create_app(settings=settings, session_factory=session_factory)
    client = cast(ClientLike, TestClient(app))

    ready = client.get("/ready")
    assert ready.status_code == 200
    assert cast(dict[str, Any], ready.json())["code"] == 10000

    response = client.post(
        "/api/v1/query",
        json={"question": "Where does alpha protocol store retrieval evidence?"},
    )
    assert response.status_code == 200
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] == 10000
    assert payload["data"]["no_answer"] is False
    assert payload["data"]["answer"]
    citations = payload["data"]["citations"]
    assert len(citations) >= 1
    assert citations[0]["source_url"].startswith("file://")
    assert "fixture://" not in citations[0]["source_url"]


def test_default_app_without_active_index_returns_ready_503_query_409(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    del db_session  # truncated KB with no index
    clear_ready_cache()
    settings = _settings_for(_chunk_config(), migrated_database.database_url)
    app = create_app(settings=settings, session_factory=session_factory)
    client = cast(ClientLike, TestClient(app))

    ready = client.get("/ready")
    assert ready.status_code == 503
    ready_payload = cast(dict[str, Any], ready.json())
    assert ready_payload["code"] == 40901
    assert ready_payload["data"]["status"] == "not_ready"

    response = client.post(
        "/api/v1/query",
        json={"question": "Which database does RAGAnchor use?"},
    )
    assert response.status_code == 409
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] == 40901
    assert payload["msg"] == "index_not_ready"
    assert payload["data"] is None


def test_ready_reports_50302_when_active_index_has_no_embeddings(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    """Empty embeddings are degraded when the KB still has active snapshot docs.

    A published empty index with zero active revisions remains ready (M3 empty
    sweep). This case seeds an active document so missing embeddings stay 50302.
    """

    clear_ready_cache()
    settings = _settings_for(_chunk_config(), migrated_database.database_url)
    kb = db_session.get(KnowledgeBase, "default")
    assert kb is not None
    db_session.add(
        Document(
            id="broken-doc",
            knowledge_base_id="default",
            source_type="local",
            external_id="broken-doc.md",
            title="Broken",
            source_url="file://broken-doc.md",
            active_revision_id=None,
        )
    )
    db_session.flush()
    db_session.add(
        DocumentRevision(
            id="broken-rev",
            document_id="broken-doc",
            content_hash="hash-broken",
            chunk_config_hash="unused",
            status="active",
        )
    )
    db_session.flush()
    document = db_session.get(Document, "broken-doc")
    assert document is not None
    document.active_revision_id = "broken-rev"
    db_session.add(
        Chunk(
            id="broken-chunk",
            revision_id="broken-rev",
            position=0,
            text="needs embedding",
            token_count=2,
            metadata_json={},
        )
    )
    broken = IndexVersion(
        id="broken-index",
        knowledge_base_id="default",
        embedding_version="fake-v1",
        model_key="fake-hash-v1",
        chunk_config_hash="unused",
        status="active",
    )
    db_session.add(broken)
    db_session.flush()
    kb.active_index_version_id = broken.id
    db_session.commit()

    app = create_app(settings=settings, session_factory=session_factory)
    client = cast(ClientLike, TestClient(app))
    response = client.get("/ready")
    assert response.status_code == 503
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] == 50302
    assert payload["data"]["status"] == "degraded"


def test_indexing_failure_survives_session_scope_rollback(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    cfg = _chunk_config()
    settings = _settings_for(cfg, migrated_database.database_url)
    ingest = DefaultIngestionService.create(db_session, chunk_config=cfg)
    staged = ingest.ingest(
        _source("# Doc\n\nBody that will fail indexing.\n", "fail-me.md"),
        "default",
    )
    db_session.commit()
    ready_revision_id = staged.revision_id

    class BoomProvider:
        model_key = "boom"
        dimensions = 8
        embedding_version = "boom-v1"

        def embed_documents(self, texts):  # type: ignore[no-untyped-def]
            raise EmbeddingProviderError("network denied")

        def embed_query(self, text: str):  # type: ignore[no-untyped-def]
            raise EmbeddingProviderError("network denied")

    with pytest.raises(EmbeddingProviderError, match="network denied"):
        with session_scope(session_factory) as scoped:
            service = DefaultIndexingService.create(
                scoped,
                settings=settings,
                provider=BoomProvider(),  # type: ignore[arg-type]
            )
            service.build_index("default")

    # The index failure is durable and parsed content remains ready for another build.
    from sqlalchemy import select

    from rag_anchor.db.models import DocumentRevision

    verify = session_factory()
    try:
        revision = verify.get(DocumentRevision, ready_revision_id)
        assert revision is not None
        assert revision.status == "ready"
        failed_indexes = verify.scalars(
            select(IndexVersion).where(IndexVersion.status == "failed")
        ).all()
        assert len(failed_indexes) >= 1
        assert all(item.status == "failed" for item in failed_indexes)
    finally:
        verify.close()


def test_ready_reports_50302_when_active_index_missing_chunk_embeddings(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    clear_ready_cache()
    # Small max_tokens forces multiple chunks so we can delete a subset.
    cfg = ChunkConfig(
        target_tokens=16,
        overlap_tokens=1,
        min_tokens=4,
        max_tokens=24,
    )
    settings = _settings_for(cfg, migrated_database.database_url)
    ingest = DefaultIngestionService.create(db_session, chunk_config=cfg)
    ingest.ingest(
        _source(
            "# Coverage Doc\n\n"
            + ("Alpha protocol stores retrieval evidence in PostgreSQL. " * 8)
            + "\n\n"
            + ("Beta protocol applies hybrid retrieval filters carefully. " * 8),
            "coverage.md",
        ),
        "default",
    )
    db_session.commit()
    indexing = DefaultIndexingService.create(
        db_session,
        settings=settings,
        provider=FakeEmbeddingProvider(dimensions=8),
    )
    published = indexing.build_index("default")
    db_session.commit()
    assert published.published is True

    from sqlalchemy import delete, select

    from rag_anchor.db.models import ChunkEmbedding

    embedding_ids = list(
        db_session.scalars(
            select(ChunkEmbedding.id).where(
                ChunkEmbedding.index_version_id == published.index_version_id
            )
        ).all()
    )
    assert len(embedding_ids) >= 2
    db_session.execute(
        delete(ChunkEmbedding).where(ChunkEmbedding.id == embedding_ids[0])
    )
    db_session.commit()
    clear_ready_cache()

    app = create_app(settings=settings, session_factory=session_factory)
    client = cast(ClientLike, TestClient(app))
    response = client.get("/ready")
    assert response.status_code == 503
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] == 50302
    assert payload["data"]["status"] == "degraded"


def test_create_app_bootstraps_default_kb_after_migrate_only(
    engine: Engine,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    """Migrate-only DBs must not stay on 40401 solely for a missing default KB."""

    from sqlalchemy import text

    from rag_anchor.db.models import KnowledgeBase

    required_tables = (
        "knowledge_bases",
        "documents",
        "document_revisions",
        "chunks",
        "chunk_embeddings",
        "index_versions",
    )

    clear_ready_cache()
    with engine.begin() as connection:
        for table in reversed(required_tables):
            connection.execute(text(f"TRUNCATE TABLE {table} CASCADE"))

    verify = session_factory()
    try:
        assert verify.get(KnowledgeBase, "default") is None
    finally:
        verify.close()

    settings = _settings_for(_chunk_config(), migrated_database.database_url)
    app = create_app(settings=settings, session_factory=session_factory)
    client = cast(ClientLike, TestClient(app))
    response = client.get("/ready")
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] != 40401
    assert response.status_code == 503
    assert payload["code"] == 40901
    assert payload["data"]["status"] == "not_ready"

    verify = session_factory()
    try:
        assert verify.get(KnowledgeBase, "default") is not None
    finally:
        verify.close()


def test_query_unknown_knowledge_base_returns_404(
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    """Explicit unknown knowledge_base_id must surface 40401, not the default KB."""

    clear_ready_cache()
    settings = _settings_for(_chunk_config(), migrated_database.database_url)
    app = create_app(settings=settings, session_factory=session_factory)
    client = cast(ClientLike, TestClient(app))

    response = client.post(
        "/api/v1/query",
        json={
            "question": "Which database does RAGAnchor use?",
            "knowledge_base_id": "does-not-exist",
        },
    )

    assert response.status_code == 404
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] == 40401


def test_query_explicit_default_knowledge_base_id_matches_omit(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    """Passing the default KB id scopes the same published index as omitting it."""

    clear_ready_cache()
    cfg = _chunk_config()
    settings = _settings_for(cfg, migrated_database.database_url)
    ingest = DefaultIngestionService.create(db_session, chunk_config=cfg)
    content = (
        "# Scoped KB\n\n"
        "Scoped knowledge base evidence lives in PostgreSQL with pgvector.\n"
    )
    ingest.ingest(_source(content, "scoped-kb.md"), "default")
    db_session.commit()
    indexing = DefaultIndexingService.create(
        db_session,
        settings=settings,
        provider=FakeEmbeddingProvider(dimensions=8),
    )
    assert indexing.build_index("default").published is True
    db_session.commit()

    app = create_app(settings=settings, session_factory=session_factory)
    client = cast(ClientLike, TestClient(app))

    omitted = client.post(
        "/api/v1/query",
        json={"question": "Where does scoped knowledge base evidence live?"},
    )
    explicit = client.post(
        "/api/v1/query",
        json={
            "question": "Where does scoped knowledge base evidence live?",
            "knowledge_base_id": settings.default_knowledge_base_id,
        },
    )

    assert omitted.status_code == 200
    assert explicit.status_code == 200
    omitted_payload = cast(dict[str, Any], omitted.json())
    explicit_payload = cast(dict[str, Any], explicit.json())
    assert omitted_payload["data"]["no_answer"] is False
    assert explicit_payload["data"]["no_answer"] is False
    assert "PostgreSQL" in omitted_payload["data"]["answer"]
    assert "PostgreSQL" in explicit_payload["data"]["answer"]


def test_console_query_batches_only_explicit_questions_in_the_pilot_library(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from collections.abc import Sequence
    from dataclasses import replace

    from rag_anchor.admin.service import AdminCatalogService
    from rag_anchor.config import get_settings
    from rag_anchor.embeddings.provider import ObservedEmbeddingBatch
    from rag_anchor.generation.fake import FakeAnswerGenerator
    from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer

    cfg = _chunk_config()
    app = create_app(
        settings=_settings_for(cfg, migrated_database.database_url),
        session_factory=session_factory,
    )
    anonymous = cast(httpx.Client, TestClient(app))
    question = "How long do we store reports? Who signs the final archive log?"
    body = {"question": question, "knowledge_base_id": "pilot", "top_k": 5}
    assert anonymous.post("/api/v1/admin/query", json=body).status_code == 401

    settings = replace(
        _settings_for(cfg, migrated_database.database_url),
        query_subquery_pilot_kb_ids=frozenset({"pilot"}),
    )
    db_session.add(KnowledgeBase(id="pilot", name="Pilot library"))
    db_session.flush()
    ingest = DefaultIngestionService.create(db_session, chunk_config=cfg)
    for library in ("default", "pilot"):
        ingest.ingest(
            _source("Reports stay on file for fourteen days.", "retention.md"), library
        )
        ingest.ingest(
            _source("The archive supervisor signs the final log.", "archive.md"),
            library,
        )
    db_session.commit()
    indexing = DefaultIndexingService.create(db_session, settings=settings)
    for library in ("default", "pilot"):
        assert indexing.build_index(library).published
        db_session.commit()

    observed: list[tuple[str, ...]] = []

    def batch(
        self: FakeEmbeddingProvider, texts: Sequence[str]
    ) -> ObservedEmbeddingBatch:
        observed.append(tuple(texts))
        return self.embed_documents_observed(texts)

    monkeypatch.setattr(
        FakeEmbeddingProvider, "embed_queries_observed", batch, raising=False
    )
    client = cast(
        httpx.Client,
        TestClient(create_app(settings=settings, session_factory=session_factory)),
    )
    boot = client.post(
        "/api/v1/auth/bootstrap",
        json={
            "username": "pilot-admin",
            "password": "synthetic-pilot-test-password",
        },
    )
    assert boot.status_code == 200, boot.json()
    headers = {"Authorization": "Bearer " + boot.json()["data"]["token"]}

    assert client.post("/api/v1/query", json=body, headers=headers).status_code == 200
    for controls in (
        {**body, "knowledge_base_id": "default"},
        {**body, "question": "How long are reports stored? Why?"},
        {**body, "question": 'Does "Who signs the log?" appear in the archive manual?'},
        {
            **body,
            "question": "How long are reports stored, and who signs the archive log?",
        },
        {**body, "question": question + ' "Notes for later"'},
    ):
        response = client.post("/api/v1/admin/query", json=controls, headers=headers)
        assert response.status_code == 200, response.json()
        assert response.headers["X-RAG-Anchor-Retrieval-Queries"] == "1"
    assert observed == []

    response = client.post("/api/v1/admin/query", json=body, headers=headers)
    assert response.status_code == 200, response.json()
    assert response.headers["X-RAG-Anchor-Retrieval-Queries"] == "3"
    assert "rag-retrieval;dur=" in response.headers["Server-Timing"]
    assert observed == [
        (question, "How long do we store reports?", "Who signs the final archive log?")
    ]

    monkeypatch.setenv("RAG_ANCHOR_QUERY_SUBQUERY_TOP5_KB_IDS", " pilot , default ,")
    parsed_ids = get_settings().query_subquery_top5_kb_ids
    assert parsed_ids == frozenset({"pilot", "default"})
    scoped = cast(
        httpx.Client,
        TestClient(
            create_app(
                settings=replace(settings, query_subquery_top5_kb_ids=parsed_ids),
                session_factory=session_factory,
            )
        ),
    )
    for route, payload, lanes, version_suffix in (
        ("/api/v1/admin/query", body, 3, "subqueries-v4"),
        ("/api/v1/admin/query", {**body, "top_k": 4}, 3, "subqueries-v2"),
        ("/api/v1/admin/query", {**body, "knowledge_base_id": "default"}, 1, ""),
        ("/api/v1/query", body, 1, ""),
    ):
        caplog.clear()
        with caplog.at_level("INFO", logger="rag_anchor.api.query"):
            scoped_response = scoped.post(route, json=payload, headers=headers)
        assert scoped_response.status_code == 200, scoped_response.json()
        trace = next(
            record for record in caplog.records if record.msg == "query_completed"
        )
        assert trace.__dict__["retrieval_query_count"] == lanes
        assert trace.__dict__["retriever_version"].partition("+")[2] == version_suffix

    def unsupported(self: FakeEmbeddingProvider, texts: Sequence[str]) -> None:
        del self, texts

    monkeypatch.setattr(FakeEmbeddingProvider, "embed_queries_observed", unsupported)
    fallback = client.post("/api/v1/admin/query", json=body, headers=headers)
    assert fallback.status_code == 200
    assert fallback.headers["X-RAG-Anchor-Retrieval-Queries"] == "1"

    def partial(
        self: FakeEmbeddingProvider, texts: Sequence[str]
    ) -> ObservedEmbeddingBatch:
        return self.embed_documents_observed(texts[:1])

    monkeypatch.setattr(FakeEmbeddingProvider, "embed_queries_observed", partial)
    failed = client.post("/api/v1/admin/query", json=body, headers=headers)
    assert failed.status_code == 502
    assert failed.json()["data"] is None

    monkeypatch.setattr(FakeEmbeddingProvider, "embed_queries_observed", batch)
    original_generate = FakeAnswerGenerator.generate

    def retire_document_while_answering(
        self: FakeAnswerGenerator, request: AnswerRequest
    ) -> GeneratedAnswer:
        response = original_generate(self, request)
        with session_factory.begin() as publication:
            AdminCatalogService(publication, settings).deactivate_document(
                request.evidence[0].chunk.document_id
            )
        return response

    monkeypatch.setattr(
        FakeAnswerGenerator, "generate", retire_document_while_answering
    )
    retired_document = client.post("/api/v1/admin/query", json=body, headers=headers)
    assert retired_document.status_code == 503
    assert retired_document.json()["data"] is None

    def deactivate_while_answering(
        self: FakeAnswerGenerator, request: AnswerRequest
    ) -> GeneratedAnswer:
        response = original_generate(self, request)
        with session_factory.begin() as publication:
            kb = publication.get(KnowledgeBase, "pilot")
            assert kb is not None
            kb.status = "inactive"
        return response

    monkeypatch.setattr(FakeAnswerGenerator, "generate", deactivate_while_answering)
    revoked = client.post("/api/v1/admin/query", json=body, headers=headers)
    assert revoked.status_code == 409
    assert revoked.json()["data"] is None


def test_console_question_restricts_generator_evidence_to_selected_documents(
    db_session: Session,
    migrated_database: Settings,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Callable, Sequence
    from dataclasses import replace

    from sqlalchemy import delete, select

    from rag_anchor.api.exceptions import DocumentImportError
    from rag_anchor.db.models import ChunkEmbedding
    from rag_anchor.embeddings.provider import ObservedEmbeddingBatch
    from rag_anchor.generation.fake import FakeAnswerGenerator
    from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer
    from rag_anchor.providers.identity import ModelEvidence
    from rag_anchor.rag.db_retrieval import build_default_pg_retriever
    from rag_anchor.rag.query import QueryService
    from rag_anchor.rag.source import default_fixture_source

    cfg = _chunk_config()
    settings = replace(
        _settings_for(cfg, migrated_database.database_url),
        query_subquery_pilot_kb_ids=frozenset({"default"}),
    )
    ingest = DefaultIngestionService.create(db_session, chunk_config=cfg)
    first = ingest.ingest(
        _source("Reports are archived for fourteen days.", "reports.md"), "default"
    )
    second = ingest.ingest(
        _source("Invoices are stored for six months.", "invoices.md"), "default"
    )
    db_session.add(KnowledgeBase(id="other", name="Other library"))
    db_session.flush()
    other = ingest.ingest(_source("A separate library.", "other.md"), "other")
    db_session.commit()
    assert (
        DefaultIndexingService.create(db_session, settings=settings)
        .build_index("default")
        .published
    )
    db_session.commit()

    observed: list[set[str]] = []
    original = FakeAnswerGenerator.generate
    during_generation: Callable[[], None] | None = None
    during_embedding: Callable[[], None] | None = None
    cloud_revoked = False

    def record(self: FakeAnswerGenerator, request: AnswerRequest) -> GeneratedAnswer:
        observed.append({item.chunk.document_id for item in request.evidence})
        if during_generation is not None:
            during_generation()
        return original(self, request)

    def batch(
        self: FakeEmbeddingProvider, texts: Sequence[str]
    ) -> ObservedEmbeddingBatch:
        result = self.embed_documents_observed(texts)
        if during_embedding is not None:
            during_embedding()
        return result

    monkeypatch.setattr(
        FakeEmbeddingProvider, "embed_queries_observed", batch, raising=False
    )
    monkeypatch.setattr(FakeAnswerGenerator, "generate", record)

    def confirm_cloud(
        kb_id: str,
        index_id: str,
        chunks: tuple[str, ...],
        *,
        deadline: float | None = None,
    ) -> None:
        if cloud_revoked:
            raise DocumentImportError("source_access_revoked", 403)

    retriever = build_default_pg_retriever(
        settings=settings, session_factory=session_factory
    )
    service = QueryService(
        default_fixture_source(),
        retriever=retriever,
        confirm_pilot_snapshot=retriever.confirm_pilot_snapshot,
        confirm_document_scope=retriever.confirm_document_scope,
        confirm_cloud_snapshot=confirm_cloud,
    )
    with TestClient(
        create_app(service, settings=settings, session_factory=session_factory)
    ) as client:
        body = {"question": "Reports are archived for fourteen days.", "top_k": 5}
        endpoint = "/api/v1/admin/query/scoped"
        assert client.post(endpoint, json=body).status_code == 401
        boot = client.post(
            "/api/v1/auth/bootstrap",
            json={
                "username": "scope-admin",
                "password": "synthetic-scope-test-password",
            },
        )
        assert boot.status_code == 200
        client.headers["Authorization"] = "Bearer " + boot.json()["data"]["token"]
        for path in ("/api/v1/admin/query", "/api/v1/query"):
            response = client.post(path, json=body)
            assert response.status_code == 200
            assert observed[-1] == {first.document_id, second.document_id}
        assert client.post(endpoint, json=body).status_code == 422
        scoped = client.post(
            endpoint, json={**body, "document_ids": [second.document_id]}
        )
        assert scoped.status_code == 200
        assert observed[-1] == {second.document_id}
        assert [c["document_id"] for c in scoped.json()["data"]["citations"]] == [
            second.document_id
        ]

        double = {
            **body,
            "question": "How long are reports archived? How long do we keep invoices?",
            "document_ids": [second.document_id],
        }
        split = client.post(endpoint, json=double)
        assert split.status_code == 200
        assert split.headers["X-RAG-Anchor-Retrieval-Queries"] == "3"
        assert observed[-1] == {second.document_id}

        for invalid in (
            None,
            [],
            [""],
            [" padded "],
            ["same", "same"],
            [f"doc-{index}" for index in range(51)],
        ):
            assert (
                client.post(
                    endpoint, json={**body, "document_ids": invalid}
                ).status_code
                == 422
            )

        for invalid_id in (other.document_id, "unknown-document"):
            unsuccessful = client.post(
                endpoint,
                json={**body, "document_ids": [second.document_id, invalid_id]},
            )
            assert unsuccessful.status_code == 409
            assert unsuccessful.json()["msg"] == "document_scope_unavailable"

        chunk_response = client.get(
            f"/api/v1/admin/revisions/{second.revision_id}/chunks"
        )
        assert chunk_response.status_code == 200
        invoice_chunk = chunk_response.json()["data"]["items"][0]["content"]
        embed = FakeEmbeddingProvider.embed_query_observed

        def unrelated_vector(
            self: FakeEmbeddingProvider, question: str
        ) -> tuple[list[float], ModelEvidence]:
            vector, evidence = embed(self, invoice_chunk)
            return [-value for value in vector], evidence

        with monkeypatch.context() as vectors:
            vectors.setattr(
                FakeEmbeddingProvider, "embed_query_observed", unrelated_vector
            )
            prior_calls = len(observed)
            no_match = client.post(
                endpoint,
                json={
                    "question": "Xylophone quartz hummingbird?",
                    "document_ids": [second.document_id],
                },
            )
            assert no_match.status_code == 200
            assert no_match.json()["data"] == {
                "answer": None,
                "citations": [],
                "no_answer": True,
                "feedback_receipt": None,
            }
            assert len(observed) == prior_calls

        def publish_new_index() -> None:
            with session_factory.begin() as writer:
                assert (
                    DefaultIndexingService.create(writer, settings=settings)
                    .build_index("default")
                    .published
                )

        cloud_revoked = True
        prior_calls = len(observed)
        denied = client.post(
            endpoint, json={**body, "document_ids": [second.document_id]}
        )
        assert denied.status_code == 403
        assert denied.json()["msg"] == "source_access_revoked"
        assert len(observed) == prior_calls
        cloud_revoked = False

        db_session.execute(
            delete(ChunkEmbedding).where(
                ChunkEmbedding.chunk_id.in_(
                    select(Chunk.id).where(Chunk.revision_id == first.revision_id)
                )
            )
        )
        db_session.commit()
        unavailable = client.post(
            endpoint,
            json={**body, "document_ids": [first.document_id, second.document_id]},
        )
        assert unavailable.status_code == 409
        assert unavailable.json()["msg"] == "document_scope_unavailable"
        publish_new_index()

        request = {**body, "document_ids": [second.document_id]}
        during_generation = publish_new_index
        replaced = client.post(endpoint, json=request)
        assert replaced.status_code == 503
        assert replaced.json()["msg"] == "index_unavailable"

        def deactivate_document(document_id: str) -> None:
            with TestClient(
                create_app(settings=settings, session_factory=session_factory)
            ) as administrator:
                result = administrator.post(
                    f"/api/v1/admin/documents/{document_id}/deactivate",
                    headers=dict(client.headers),
                )
                assert result.status_code == 200

        def deactivate_selected() -> None:
            nonlocal cloud_revoked
            deactivate_document(second.document_id)
            cloud_revoked = True

        during_generation = deactivate_selected
        raced = client.post(endpoint, json=double)
        assert raced.status_code == 409
        assert raced.json()["msg"] == "document_scope_unavailable"
        assert raced.json()["data"] == {"reason": "document_scope_unavailable"}
        cloud_revoked = False
        assert client.post(endpoint, json=request).status_code == 409

        def deactivate_during_embedding() -> None:
            deactivate_document(first.document_id)

        during_generation = None
        during_embedding = deactivate_during_embedding
        prior_calls = len(observed)
        pre_generation_race = client.post(
            endpoint, json={**double, "document_ids": [first.document_id]}
        )
        assert pre_generation_race.status_code == 409
        assert pre_generation_race.json()["msg"] == "document_scope_unavailable"
        assert len(observed) == prior_calls
