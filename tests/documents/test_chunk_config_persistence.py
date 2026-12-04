"""Persistence rules for ChunkConfig JSON, hashes, and KB defaults."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.config import Settings
from rag_anchor.db.models import (
    DocumentRevision,
    DocumentSourceContent,
    KnowledgeBaseChunkConfig,
)
from rag_anchor.db.repositories import (
    DocumentRecord,
    RevisionRecord,
    SqlAlchemyDocumentRepository,
    SqlAlchemyKnowledgeBaseChunkConfigRepository,
    SqlAlchemySourceContentRepository,
)
from rag_anchor.documents.chunk_config import ChunkConfig, chunk_config_from_json

pytestmark = pytest.mark.integration


def test_new_revision_stores_complete_config_json_and_hash(
    db_session: Session, migrated_database: Settings
) -> None:
    kb = migrated_database.default_knowledge_base_id
    repo = SqlAlchemyDocumentRepository(db_session)
    config = ChunkConfig(target_tokens=256, overlap_tokens=32, max_tokens=400)
    document = repo.upsert_document(
        DocumentRecord(
            id="doc-new-cfg",
            knowledge_base_id=kb,
            source_type="upload",
            external_id="ext-1",
            title="New",
            source_url="upload://ext-1",
            active_revision_id=None,
        )
    )
    revision = repo.create_revision(
        RevisionRecord(
            id="rev-new-cfg",
            document_id=document.id,
            content_hash="abc",
            chunk_config_hash=config.stable_hash(),
            status="ready",
            source_updated_at=datetime(2026, 11, 5, tzinfo=UTC),
            chunk_config_json=config.to_json_dict(),
        )
    )
    db_session.commit()

    row = db_session.get(DocumentRevision, revision.id)
    assert row is not None
    assert row.chunk_config_hash == config.stable_hash()
    assert row.chunk_config_json is not None
    restored = chunk_config_from_json(row.chunk_config_json)
    assert restored.stable_hash() == config.stable_hash()
    assert revision.config_replayable is True


def test_historical_revision_keeps_null_json_and_is_not_replayable(
    db_session: Session, migrated_database: Settings
) -> None:
    kb = migrated_database.default_knowledge_base_id
    repo = SqlAlchemyDocumentRepository(db_session)
    legacy_hash = "a" * 64
    document = repo.upsert_document(
        DocumentRecord(
            id="doc-hist",
            knowledge_base_id=kb,
            source_type="local_file",
            external_id="legacy.md",
            title="Legacy",
            source_url="file://legacy.md",
            active_revision_id=None,
        )
    )
    revision = repo.create_revision(
        RevisionRecord(
            id="rev-hist",
            document_id=document.id,
            content_hash="def",
            chunk_config_hash=legacy_hash,
            status="active",
            chunk_config_json=None,
        )
    )
    db_session.commit()

    row = db_session.get(DocumentRevision, revision.id)
    assert row is not None
    assert row.chunk_config_hash == legacy_hash
    assert row.chunk_config_json is None
    assert revision.config_replayable is False


def test_kb_default_config_change_does_not_mutate_existing_revision(
    db_session: Session, migrated_database: Settings
) -> None:
    kb = migrated_database.default_knowledge_base_id
    doc_repo = SqlAlchemyDocumentRepository(db_session)
    cfg_repo = SqlAlchemyKnowledgeBaseChunkConfigRepository(db_session)
    original = ChunkConfig()
    cfg_repo.upsert(
        knowledge_base_id=kb,
        config=original,
        updated_by="admin-1",
    )
    document = doc_repo.upsert_document(
        DocumentRecord(
            id="doc-stable",
            knowledge_base_id=kb,
            source_type="upload",
            external_id="stable",
            title="Stable",
            source_url="upload://stable",
            active_revision_id=None,
        )
    )
    revision = doc_repo.create_revision(
        RevisionRecord(
            id="rev-stable",
            document_id=document.id,
            content_hash="ghi",
            chunk_config_hash=original.stable_hash(),
            status="ready",
            chunk_config_json=None,  # historical-style null
        )
    )
    db_session.flush()

    changed = ChunkConfig(target_tokens=128, overlap_tokens=16, max_tokens=200)
    cfg_repo.upsert(
        knowledge_base_id=kb,
        config=changed,
        updated_by="admin-2",
    )
    db_session.commit()

    row = db_session.get(DocumentRevision, revision.id)
    assert row is not None
    assert row.chunk_config_hash == original.stable_hash()
    assert row.chunk_config_json is None
    assert row.chunk_config_hash != changed.stable_hash()

    kb_row = db_session.get(KnowledgeBaseChunkConfig, kb)
    assert kb_row is not None
    assert kb_row.config_hash == changed.stable_hash()
    assert kb_row.updated_by == "admin-2"


def test_source_content_stored_exactly_after_decode(
    db_session: Session, migrated_database: Settings
) -> None:
    kb = migrated_database.default_knowledge_base_id
    doc_repo = SqlAlchemyDocumentRepository(db_session)
    source_repo = SqlAlchemySourceContentRepository(db_session)
    document = doc_repo.upsert_document(
        DocumentRecord(
            id="doc-src",
            knowledge_base_id=kb,
            source_type="upload",
            external_id="src-1",
            title="Src",
            source_url="upload://src-1",
            active_revision_id=None,
        )
    )
    exact = "  pad\r\n行尾空格  \r\n"
    from rag_anchor.documents.parsers import content_hash

    source_repo.upsert(
        document_id=document.id,
        content=exact,
        content_hash=content_hash(exact),
        encoding="utf-8",
    )
    db_session.commit()

    loaded = source_repo.get(document.id)
    assert loaded is not None
    assert loaded.content == exact
    assert loaded.content.encode("utf-8") == exact.encode("utf-8")

    row = db_session.scalar(
        select(DocumentSourceContent).where(
            DocumentSourceContent.document_id == document.id
        )
    )
    assert row is not None
    assert row.content == exact
    assert row.encoding == "utf-8"


def test_chunk_config_json_roundtrip_uses_stable_hash_algorithm() -> None:
    config = ChunkConfig(target_tokens=200, overlap_tokens=20, max_tokens=300)
    payload = config.to_json_dict()
    restored = chunk_config_from_json(payload)
    assert restored == config
    assert restored.stable_hash() == config.stable_hash()
    # Must not invent a second hashing format.
    assert len(restored.stable_hash()) == 64
