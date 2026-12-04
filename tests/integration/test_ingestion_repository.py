"""Integration tests for versioned document ingestion against PostgreSQL."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.config import Settings
from rag_anchor.db.models import Document, DocumentRevision
from rag_anchor.db.repositories import SqlAlchemyDocumentRepository
from rag_anchor.documents.chunk_config import ChunkConfig
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.documents.models import SourceDocument
from rag_anchor.sources.local_files import LocalFileSource

pytestmark = pytest.mark.integration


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


def test_ingest_stages_ready_revision_with_chunks(
    db_session: Session, migrated_database: Settings
) -> None:
    service = DefaultIngestionService.create(
        db_session,
        chunk_config=ChunkConfig(
            target_tokens=64,
            overlap_tokens=8,
            min_tokens=4,
            max_tokens=120,
        ),
    )
    result = service.ingest(
        _source("# Title\n\nPostgreSQL stores ready revisions.\n"),
        migrated_database.default_knowledge_base_id,
    )
    db_session.commit()

    assert result.status == "ready"
    assert result.chunk_count >= 1

    document = db_session.get(Document, result.document_id)
    assert document is not None
    assert document.active_revision_id is None

    revision = db_session.get(DocumentRevision, result.revision_id)
    assert revision is not None
    assert revision.status == "ready"
    assert revision.source_updated_at == datetime(2026, 1, 1, tzinfo=UTC)

    repo = SqlAlchemyDocumentRepository(db_session)
    chunks = repo.list_chunks(result.revision_id)
    assert len(chunks) == result.chunk_count
    assert all(chunk.token_count > 0 for chunk in chunks)
    assert all(chunk.metadata.get("chunk_config_hash") for chunk in chunks)


def test_ingest_idempotent_and_config_change(
    db_session: Session, migrated_database: Settings
) -> None:
    kb = migrated_database.default_knowledge_base_id
    content = "# Title\n\n" + ("token " * 50) + "\n"
    config_a = ChunkConfig(
        target_tokens=64, overlap_tokens=8, min_tokens=4, max_tokens=120
    )
    service_a = DefaultIngestionService.create(db_session, chunk_config=config_a)
    first = service_a.ingest(_source(content), kb)
    second = service_a.ingest(_source(content), kb)
    assert first.revision_id == second.revision_id

    config_b = ChunkConfig(
        target_tokens=32, overlap_tokens=4, min_tokens=4, max_tokens=80
    )
    service_b = DefaultIngestionService.create(db_session, chunk_config=config_b)
    third = service_b.ingest(_source(content), kb)
    db_session.commit()
    assert third.revision_id != first.revision_id

    revisions = db_session.scalars(
        select(DocumentRevision).where(
            DocumentRevision.document_id == first.document_id
        )
    ).all()
    assert len(revisions) == 2
    assert {revision.status for revision in revisions} == {"ready"}


def test_local_file_source_roundtrip_ingest(
    db_session: Session, migrated_database: Settings, tmp_path: Path
) -> None:
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "doc.md").write_text(
        "# Nested\n\nFixture body for integration.\n", encoding="utf-8"
    )
    docs = LocalFileSource(tmp_path).load_documents()
    assert len(docs) == 1
    service = DefaultIngestionService.create(db_session)
    result = service.ingest(docs[0], migrated_database.default_knowledge_base_id)
    db_session.commit()
    assert result.status == "ready"
    assert result.chunk_count >= 1
