"""Unit tests for IndexingService failure and isolation behavior."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from rag_anchor.db.repositories import ChunkRecord, RevisionRecord
from rag_anchor.embeddings.fake import FakeEmbeddingProvider
from rag_anchor.embeddings.indexing import DefaultIndexingService
from rag_anchor.embeddings.provider import EmbeddingProviderError
from rag_anchor.jobs.runner import JobCancelled
from rag_anchor.rag.vector_store import EmbeddingRecord


@dataclass
class _FakeKB:
    id: str = "default"
    active_index_version_id: str | None = None


@dataclass
class _FakeIndexVersion:
    id: str
    knowledge_base_id: str
    embedding_version: str
    model_key: str
    chunk_config_hash: str
    status: str


@dataclass
class _FakeSession:
    knowledge_base: _FakeKB = field(default_factory=_FakeKB)
    index_versions: dict[str, Any] = field(default_factory=lambda: dict[str, Any]())
    added: list[Any] = field(default_factory=lambda: list[Any]())
    persisted_embeddings: list[Any] = field(default_factory=lambda: list[Any]())

    def get(self, model: type[Any], ident: str) -> Any:
        name = getattr(model, "__name__", str(model))
        if name == "KnowledgeBase":
            return self.knowledge_base if ident == self.knowledge_base.id else None
        if name == "IndexVersion":
            return self.index_versions.get(ident)
        return None

    def add(self, obj: Any) -> None:
        self.added.append(obj)
        is_index = obj.__class__.__name__ == "IndexVersion"
        if isinstance(obj, _FakeIndexVersion) or is_index:
            self.index_versions[obj.id] = obj

    def flush(self) -> None:
        for obj in self.added:
            missing = obj.id not in self.index_versions
            if obj.__class__.__name__ == "IndexVersion" and missing:
                self.index_versions[obj.id] = obj

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def get_bind(self) -> None:
        return None

    def scalars(self, _stmt: Any) -> Any:
        class _Result:
            def __init__(self, rows: list[Any]) -> None:
                self._rows = rows

            def all(self) -> list[Any]:
                return list(self._rows)

        return _Result(self.persisted_embeddings)

    def scalar(self, _stmt: Any) -> Any:
        return len(self.persisted_embeddings)


@dataclass
class _Repo:
    snapshot: tuple[RevisionRecord, ...]
    chunks_by_revision: dict[str, tuple[ChunkRecord, ...]]
    statuses: dict[str, str] = field(default_factory=lambda: dict[str, str]())
    published: list[tuple[str, str, tuple[str, ...]]] = field(
        default_factory=lambda: list[tuple[str, str, tuple[str, ...]]]()
    )

    def list_snapshot_revisions(
        self, knowledge_base_id: str
    ) -> tuple[RevisionRecord, ...]:
        assert knowledge_base_id == "default"
        return self.snapshot

    def list_chunks(self, revision_id: str) -> tuple[ChunkRecord, ...]:
        return self.chunks_by_revision[revision_id]

    def publish_index(
        self,
        knowledge_base_id: str,
        index_version_id: str,
        revision_ids: tuple[str, ...],
        *,
        expected_active_index_version_id: str | None = None,
        require_current: bool = False,
    ) -> None:
        del expected_active_index_version_id, require_current
        self.published.append((knowledge_base_id, index_version_id, revision_ids))
        for revision_id in revision_ids:
            self.statuses[revision_id] = "active"

    def set_revision_status(self, revision_id: str, status: str) -> RevisionRecord:
        self.statuses[revision_id] = status
        for revision in self.snapshot:
            if revision.id == revision_id:
                return RevisionRecord(
                    id=revision.id,
                    document_id=revision.document_id,
                    content_hash=revision.content_hash,
                    chunk_config_hash=revision.chunk_config_hash,
                    status=status,  # type: ignore[arg-type]
                    source_updated_at=revision.source_updated_at,
                )
        raise ValueError(f"revision not found: {revision_id}")


@dataclass
class _Store:
    records: list[EmbeddingRecord] = field(
        default_factory=lambda: list[EmbeddingRecord]()
    )
    fail: bool = False
    session: _FakeSession | None = None

    def upsert_embeddings(self, records: list[EmbeddingRecord] | Any) -> None:
        if self.fail:
            raise RuntimeError("vector store write failed")
        persisted = list(records)
        self.records.extend(persisted)
        if self.session is not None:
            self.session.persisted_embeddings.extend(persisted)

    def search(self, request: Any) -> tuple[Any, ...]:
        return ()


@dataclass
class _FailingProvider:
    model_key: str = "fail"
    dimensions: int = 8
    embedding_version: str = "fail-v1"
    fail_on_batch: int = 0
    _calls: int = 0

    def embed_documents(self, texts: list[str] | Any) -> list[list[float]]:
        self._calls += 1
        if self._calls > self.fail_on_batch:
            raise EmbeddingProviderError("provider boom")
        return FakeEmbeddingProvider(dimensions=self.dimensions).embed_documents(texts)

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


@dataclass
class _BadDimensionProvider:
    model_key: str = "bad-dim"
    dimensions: int = 8
    embedding_version: str = "bad-v1"

    def embed_documents(self, texts: list[str] | Any) -> list[list[float]]:
        # Deliberately wrong width to exercise dimension validation.
        return [[0.0, 1.0] for _ in texts]

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


def _chunk(revision_id: str, chunk_id: str, text: str, cfg: str) -> ChunkRecord:
    return ChunkRecord(
        id=chunk_id,
        revision_id=revision_id,
        position=0,
        text=text,
        token_count=1,
        metadata={"chunk_config_hash": cfg},
    )


def test_provider_failure_preserves_ready_revisions_and_actives() -> None:
    cfg = "cfg-hash"
    ready = RevisionRecord(
        id="rev-ready",
        document_id="doc-1",
        content_hash="h-ready",
        chunk_config_hash=cfg,
        status="ready",
    )
    active = RevisionRecord(
        id="rev-active",
        document_id="doc-2",
        content_hash="h-active",
        chunk_config_hash=cfg,
        status="active",
    )
    session = _FakeSession()
    # Patch IndexVersion creation: DefaultIndexingService adds real ORM objects.
    # Use a thin wrapper that records IndexVersion-like objects via duck typing.
    repo = _Repo(
        snapshot=(ready, active),
        chunks_by_revision={
            "rev-ready": (_chunk("rev-ready", "c1", "ready text", cfg),),
            "rev-active": (_chunk("rev-active", "c2", "active text", cfg),),
        },
        statuses={"rev-ready": "ready", "rev-active": "active"},
    )
    store = _Store()
    service = DefaultIndexingService(
        repository=repo,  # type: ignore[arg-type]
        vector_store=store,  # type: ignore[arg-type]
        provider=_FailingProvider(fail_on_batch=0),  # type: ignore[arg-type]
        session=session,  # type: ignore[arg-type]
        chunk_config_hash=cfg,
        batch_size=1,
    )

    with pytest.raises(EmbeddingProviderError, match="provider boom"):
        service.build_index("default")

    assert repo.statuses["rev-ready"] == "ready"
    assert repo.statuses["rev-active"] == "active"
    assert repo.published == []
    # New index version marked failed
    assert len(session.index_versions) == 1
    only = next(iter(session.index_versions.values()))
    assert only.status == "failed"


def test_partial_batch_failure_preserves_prior_active_status() -> None:
    cfg = "cfg-hash"
    ready = RevisionRecord(
        id="rev-ready",
        document_id="doc-1",
        content_hash="h1",
        chunk_config_hash=cfg,
        status="ready",
    )
    session = _FakeSession()
    repo = _Repo(
        snapshot=(ready,),
        chunks_by_revision={
            "rev-ready": (
                _chunk("rev-ready", "c1", "a", cfg),
                _chunk("rev-ready", "c2", "b", cfg),
            ),
        },
        statuses={"rev-ready": "ready"},
    )
    service = DefaultIndexingService(
        repository=repo,  # type: ignore[arg-type]
        vector_store=_Store(),  # type: ignore[arg-type]
        provider=_FailingProvider(fail_on_batch=1),  # type: ignore[arg-type]
        session=session,  # type: ignore[arg-type]
        chunk_config_hash=cfg,
        batch_size=1,
    )
    with pytest.raises(EmbeddingProviderError):
        service.build_index("default")
    assert repo.statuses["rev-ready"] == "ready"
    assert repo.published == []


def test_cancel_checkpoint_runs_before_publish() -> None:
    cfg = "cfg-hash"
    ready = RevisionRecord(
        id="rev-ready",
        document_id="doc-1",
        content_hash="h1",
        chunk_config_hash=cfg,
        status="ready",
    )
    session = _FakeSession()
    repo = _Repo(
        snapshot=(ready,),
        chunks_by_revision={
            "rev-ready": (_chunk("rev-ready", "c1", "text", cfg),),
        },
        statuses={"rev-ready": "ready"},
    )
    service = DefaultIndexingService(
        repository=repo,  # type: ignore[arg-type]
        vector_store=_Store(session=session),  # type: ignore[arg-type]
        provider=FakeEmbeddingProvider(dimensions=8),
        session=session,  # type: ignore[arg-type]
        chunk_config_hash=cfg,
    )
    checkpoints = 0

    def checkpoint() -> None:
        nonlocal checkpoints
        checkpoints += 1
        if checkpoints == 2:
            raise JobCancelled()

    with pytest.raises(JobCancelled):
        service.build_index("default", progress_callback=checkpoint)

    assert checkpoints == 2
    assert repo.published == []


def test_dimension_mismatch_from_provider_fails_build() -> None:
    cfg = "cfg-hash"
    ready = RevisionRecord(
        id="rev-ready",
        document_id="doc-1",
        content_hash="h1",
        chunk_config_hash=cfg,
        status="ready",
    )
    session = _FakeSession()
    repo = _Repo(
        snapshot=(ready,),
        chunks_by_revision={
            "rev-ready": (_chunk("rev-ready", "c1", "text", cfg),),
        },
        statuses={"rev-ready": "ready"},
    )
    service = DefaultIndexingService(
        repository=repo,  # type: ignore[arg-type]
        vector_store=_Store(),  # type: ignore[arg-type]
        provider=_BadDimensionProvider(),  # type: ignore[arg-type]
        session=session,  # type: ignore[arg-type]
        chunk_config_hash=cfg,
    )
    with pytest.raises(EmbeddingProviderError, match="dimension mismatch"):
        service.build_index("default")
    assert repo.statuses["rev-ready"] == "ready"


def test_empty_snapshot_publishes_empty_index() -> None:
    """Empty ready/active snapshot must publish a zero-embedding active index."""

    session = _FakeSession()
    # Prior active index that must be superseded by the empty publish path.
    session.knowledge_base.active_index_version_id = "old-index"
    repo = _Repo(snapshot=(), chunks_by_revision={})
    service = DefaultIndexingService(
        repository=repo,  # type: ignore[arg-type]
        vector_store=_Store(),  # type: ignore[arg-type]
        provider=FakeEmbeddingProvider(),
        session=session,  # type: ignore[arg-type]
        chunk_config_hash="cfg",
    )
    result = service.build_index("default")
    assert result.published is True
    assert result.document_count == 0
    assert result.chunk_count == 0
    assert result.embedding_count == 0
    assert len(repo.published) == 1
    kb_id, index_version_id, revision_ids = repo.published[0]
    assert kb_id == "default"
    assert index_version_id == result.index_version_id
    assert revision_ids == ()


def test_remote_embedding_failure_does_not_publish() -> None:
    """http_json embedding failure must not publish or replace the active index."""

    from rag_anchor.embeddings.remote import HttpJsonEmbeddingProvider
    from rag_anchor.providers.http_json import HttpJsonTransport

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        calls["n"] += 1
        return httpx.Response(500, json={"error": "boom"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    transport = HttpJsonTransport(
        endpoint="https://example.invalid/emb",
        token="secret",
        connect_timeout_seconds=5.0,
        read_timeout_seconds=30.0,
        total_timeout_seconds=35.0,
        max_retries=0,
        role="embedding",
        client=client,
    )
    provider = HttpJsonEmbeddingProvider(
        model_key="remote-emb",
        dimensions=3,
        embedding_version="remote-v1",
        remote_batch_size=32,
        transport=transport,
    )
    cfg = "hash-cfg"
    ready = RevisionRecord(
        id="rev-ready",
        document_id="doc-1",
        content_hash="h-ready",
        chunk_config_hash=cfg,
        status="ready",
    )
    active = RevisionRecord(
        id="rev-active",
        document_id="doc-2",
        content_hash="h-active",
        chunk_config_hash=cfg,
        status="active",
    )
    session = _FakeSession()
    repo = _Repo(
        snapshot=(ready, active),
        chunks_by_revision={
            "rev-ready": (_chunk("rev-ready", "c1", "ready text", cfg),),
            "rev-active": (_chunk("rev-active", "c2", "active text", cfg),),
        },
        statuses={"rev-ready": "ready", "rev-active": "active"},
    )
    service = DefaultIndexingService(
        repository=repo,  # type: ignore[arg-type]
        vector_store=_Store(),  # type: ignore[arg-type]
        provider=provider,
        session=session,  # type: ignore[arg-type]
        chunk_config_hash=cfg,
        batch_size=8,
    )
    with pytest.raises(EmbeddingProviderError):
        service.build_index("default")
    assert repo.statuses["rev-ready"] == "ready"
    assert repo.statuses["rev-active"] == "active"
    assert repo.published == []
    assert calls["n"] >= 1
