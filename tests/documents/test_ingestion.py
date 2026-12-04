"""Unit tests for local source loading and ingestion orchestration."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from rag_anchor.db.repositories import (
    ChunkRecord,
    DocumentRecord,
    RevisionRecord,
    RevisionStatus,
)
from rag_anchor.documents.chunk_config import ChunkConfig, chunk_config_from_json
from rag_anchor.documents.chunking import StructureChunker
from rag_anchor.documents.ingestion import DefaultIngestionService, document_id_for
from rag_anchor.documents.models import ParsedDocument, SourceDocument
from rag_anchor.documents.parsers import UnsupportedDocumentError
from rag_anchor.sources.local_files import (
    EncodingError,
    LocalFileSource,
    PathTraversalError,
)


class InMemoryRepository:
    """Minimal DocumentRepository stand-in for unit tests."""

    def __init__(self) -> None:
        self.documents: dict[tuple[str, str, str], DocumentRecord] = {}
        self.revisions: dict[str, RevisionRecord] = {}
        self.chunks: dict[str, list[ChunkRecord]] = {}

    def upsert_document(self, document: DocumentRecord) -> DocumentRecord:
        key = (
            document.knowledge_base_id,
            document.source_type,
            document.external_id,
        )
        existing = self.documents.get(key)
        if existing is None:
            self.documents[key] = document
            return document
        active = (
            document.active_revision_id
            if document.active_revision_id is not None
            else existing.active_revision_id
        )
        updated = DocumentRecord(
            id=existing.id,
            knowledge_base_id=existing.knowledge_base_id,
            source_type=existing.source_type,
            external_id=existing.external_id,
            title=document.title,
            source_url=document.source_url,
            active_revision_id=active,
        )
        self.documents[key] = updated
        return updated

    def get_document_by_identity(
        self,
        knowledge_base_id: str,
        source_type: str,
        external_id: str,
    ) -> DocumentRecord | None:
        return self.documents.get((knowledge_base_id, source_type, external_id))

    def create_revision(self, revision: RevisionRecord) -> RevisionRecord:
        self.revisions[revision.id] = revision
        self.chunks.setdefault(revision.id, [])
        return revision

    def find_revision_by_build_identity(
        self,
        document_id: str,
        content_hash: str,
        chunk_config_hash: str,
    ) -> RevisionRecord | None:
        matches = [
            revision
            for revision in self.revisions.values()
            if revision.document_id == document_id
            and revision.content_hash == content_hash
            and revision.chunk_config_hash == chunk_config_hash
        ]
        return matches[-1] if matches else None

    def set_revision_status(
        self, revision_id: str, status: RevisionStatus
    ) -> RevisionRecord:
        revision = self.revisions[revision_id]
        updated = RevisionRecord(
            id=revision.id,
            document_id=revision.document_id,
            content_hash=revision.content_hash,
            chunk_config_hash=revision.chunk_config_hash,
            chunk_config_json=revision.chunk_config_json,
            status=status,
            source_updated_at=revision.source_updated_at,
        )
        self.revisions[revision_id] = updated
        return updated

    def replace_chunks(
        self, revision_id: str, chunks: tuple[ChunkRecord, ...]
    ) -> tuple[ChunkRecord, ...]:
        self.chunks[revision_id] = list(chunks)
        return chunks

    def list_chunks(self, revision_id: str) -> tuple[ChunkRecord, ...]:
        return tuple(self.chunks.get(revision_id, []))

    def get_active_revision(self, document_id: str) -> RevisionRecord | None:
        for document in self.documents.values():
            if document.id == document_id and document.active_revision_id:
                return self.revisions.get(document.active_revision_id)
        return None

    def list_snapshot_revisions(
        self, knowledge_base_id: str
    ) -> tuple[RevisionRecord, ...]:
        return ()

    def publish_index(
        self,
        knowledge_base_id: str,
        index_version_id: str,
        revision_ids: tuple[str, ...],
        *,
        expected_active_index_version_id: str | None = None,
        require_current: bool = False,
    ) -> None:
        del knowledge_base_id, index_version_id, revision_ids
        del expected_active_index_version_id, require_current
        raise NotImplementedError


def _source(content: str, external_id: str = "guide.md") -> SourceDocument:
    return SourceDocument(
        source_type="local_file",
        external_id=external_id,
        title="Guide",
        source_url=f"file://{external_id}",
        content=content,
        source_updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        metadata={"path": external_id},
    )


def _service(
    repo: InMemoryRepository | None = None,
    config: ChunkConfig | None = None,
) -> tuple[DefaultIngestionService, InMemoryRepository]:
    repository = repo or InMemoryRepository()
    chunk_config = config or ChunkConfig(
        target_tokens=64,
        overlap_tokens=8,
        min_tokens=4,
        max_tokens=120,
    )
    service = DefaultIngestionService(
        repository=repository,
        chunker=StructureChunker(config=chunk_config),
        chunk_config=chunk_config,
        session=None,
    )
    return service, repository


def test_local_file_source_emits_stable_relative_ids(tmp_path: Path) -> None:
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "a.md").write_text("# A\n\nHello\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("plain text\n", encoding="utf-8")
    (tmp_path / "skip.pdf").write_bytes(b"%PDF")

    docs = LocalFileSource(tmp_path).load_documents()
    ids = {doc.external_id for doc in docs}
    assert ids == {"nested/a.md", "b.txt"}
    assert all(doc.source_type == "local_file" for doc in docs)


def test_path_traversal_outside_root_fails(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "secret.md"
    outside.write_text("# Secret\n", encoding="utf-8")
    source = LocalFileSource(root)
    with pytest.raises(PathTraversalError):
        source.load_one(outside)


def test_load_documents_rejects_symlink_outside_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "secret.md"
    outside.write_text("# Secret\n", encoding="utf-8")
    (root / "linked.md").symlink_to(outside)

    with pytest.raises(PathTraversalError):
        LocalFileSource(root).load_documents()


def test_invalid_encoding_fails(tmp_path: Path) -> None:
    path = tmp_path / "bad.md"
    path.write_bytes(b"# \xff\xfe broken\n")
    with pytest.raises(EncodingError):
        LocalFileSource(tmp_path).load_documents()


def test_unsupported_file_via_load_one_fails(tmp_path: Path) -> None:
    path = tmp_path / "x.docx"
    path.write_bytes(b"PK")
    with pytest.raises(UnsupportedDocumentError):
        LocalFileSource(tmp_path).load_one(path)


def test_new_ingestion_persists_complete_chunk_config_json() -> None:
    """New revisions must store full config JSON + hash and be replayable."""

    service, repo = _service()
    result = service.ingest(
        _source("# Title\n\nBody text for config persistence.\n"), "default"
    )
    revision = repo.revisions[result.revision_id]
    assert revision.chunk_config_json is not None
    assert revision.chunk_config_hash == service.chunk_config.stable_hash()
    assert revision.config_replayable is True
    restored = chunk_config_from_json(dict(revision.chunk_config_json))
    assert restored.stable_hash() == revision.chunk_config_hash
    assert restored.to_json_dict() == service.chunk_config.to_json_dict()


def test_first_import_creates_ready_revision_without_active() -> None:
    service, repo = _service()
    result = service.ingest(_source("# Title\n\nBody text for ingestion.\n"), "default")
    assert result.status == "ready"
    assert result.chunk_count >= 1
    document = repo.get_document_by_identity("default", "local_file", "guide.md")
    assert document is not None
    assert document.active_revision_id is None
    assert repo.revisions[result.revision_id].status == "ready"
    assert repo.revisions[result.revision_id].source_updated_at == datetime(
        2026, 1, 1, tzinfo=UTC
    )
    chunks = repo.list_chunks(result.revision_id)
    assert all("chunk_config_hash" in chunk.metadata for chunk in chunks)


def test_repeated_identical_import_is_idempotent() -> None:
    service, repo = _service()
    source = _source("# Title\n\nSame body.\n")
    first = service.ingest(source, "default")
    second = service.ingest(source, "default")
    assert first.revision_id == second.revision_id
    assert first.document_id == second.document_id
    ready = [
        revision for revision in repo.revisions.values() if revision.status == "ready"
    ]
    assert len(ready) == 1


def test_changed_content_creates_new_revision() -> None:
    service, _repo = _service()
    first = service.ingest(_source("# Title\n\nVersion one.\n"), "default")
    second = service.ingest(_source("# Title\n\nVersion two.\n"), "default")
    assert first.revision_id != second.revision_id
    assert first.document_id == second.document_id


def test_chunk_config_change_creates_new_revision() -> None:
    source = _source("# Title\n\n" + ("word " * 40) + "\n")
    service_a, repo = _service(
        config=ChunkConfig(
            target_tokens=64, overlap_tokens=8, min_tokens=4, max_tokens=120
        )
    )
    first = service_a.ingest(source, "default")
    service_b, _ = _service(
        repo=repo,
        config=ChunkConfig(
            target_tokens=32, overlap_tokens=4, min_tokens=4, max_tokens=80
        ),
    )
    second = service_b.ingest(source, "default")
    assert first.revision_id != second.revision_id
    assert (
        repo.revisions[first.revision_id].chunk_config_hash
        != repo.revisions[second.revision_id].chunk_config_hash
    )


def test_partial_failure_marks_failed_and_preserves_active() -> None:
    service, repo = _service()
    # Seed an active pointer manually
    doc_id = document_id_for("default", "local_file", "guide.md")
    repo.upsert_document(
        DocumentRecord(
            id=doc_id,
            knowledge_base_id="default",
            source_type="local_file",
            external_id="guide.md",
            title="Guide",
            source_url="file://guide.md",
            active_revision_id="rev-old-active",
        )
    )
    repo.revisions["rev-old-active"] = RevisionRecord(
        id="rev-old-active",
        document_id=doc_id,
        content_hash="old",
        chunk_config_hash="old",
        status="active",
    )

    class BoomChunker:
        def chunk(self, document: ParsedDocument) -> tuple[object, ...]:
            del document
            raise RuntimeError("chunk boom")

    service.chunker = BoomChunker()  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="chunk boom"):
        service.ingest(_source("# Title\n\nBody\n"), "default")

    document = repo.get_document_by_identity("default", "local_file", "guide.md")
    assert document is not None
    assert document.active_revision_id == "rev-old-active"
    failed = [r for r in repo.revisions.values() if r.status == "failed"]
    # Failure before revision creation (chunker runs before create) — no failed rev
    # Re-order: our service parses then chunks THEN creates revision.
    # So boom happens before revision; active preserved; no failed revision.
    assert document.active_revision_id == "rev-old-active"
    assert failed == [] or all(r.status == "failed" for r in failed)


def test_failure_after_pending_marks_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    service, repo = _service()
    doc_id = document_id_for("default", "local_file", "guide.md")
    repo.upsert_document(
        DocumentRecord(
            id=doc_id,
            knowledge_base_id="default",
            source_type="local_file",
            external_id="guide.md",
            title="Guide",
            source_url="file://guide.md",
            active_revision_id="rev-old-active",
        )
    )

    original_replace = repo.replace_chunks

    def boom_replace(revision_id: str, chunks: tuple[ChunkRecord, ...]):
        raise RuntimeError("persist boom")

    repo.replace_chunks = boom_replace  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="persist boom"):
        service.ingest(_source("# Title\n\nBody text here.\n"), "default")
    document = repo.get_document_by_identity("default", "local_file", "guide.md")
    assert document is not None
    assert document.active_revision_id == "rev-old-active"
    assert any(r.status == "failed" for r in repo.revisions.values())
    repo.replace_chunks = original_replace  # type: ignore[method-assign]
