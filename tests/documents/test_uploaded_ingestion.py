"""Ingestion path for upload previews: identity, source content, config JSON."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from rag_anchor.config import Settings
from rag_anchor.db.models import Admin, DocumentRevision
from rag_anchor.db.repositories import SqlAlchemySourceContentRepository
from rag_anchor.documents.chunk_config import ChunkConfig
from rag_anchor.documents.ingestion import (
    DefaultIngestionService,
    document_id_for,
    revision_id_for,
)
from rag_anchor.documents.models import SourceDocument
from rag_anchor.documents.parsers import content_hash, parse_source
from rag_anchor.uploads.service import PreviewService

pytestmark = pytest.mark.integration


def _ensure_admin(session: Session, admin_id: str = "upload-admin") -> str:
    if session.get(Admin, admin_id) is None:
        session.add(
            Admin(
                id=admin_id,
                username=f"user-{admin_id}",
                password_hash="not-a-real-hash",
            )
        )
        session.flush()
    return admin_id


def test_parse_source_uses_filename_metadata_for_uuid_external_id() -> None:
    source = SourceDocument(
        source_type="upload",
        external_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        title="Hello",
        source_url="upload://aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        content="# Hello\n\nbody\n",
        source_updated_at=datetime.now(UTC),
        metadata={"filename": "hello.md", "source_type": "upload"},
    )
    parsed = parse_source(source)
    assert parsed.content_hash == content_hash(source.content)
    assert parsed.sections


def test_consume_then_ingest_persists_exact_source_and_full_config(
    db_session: Session, migrated_database: Settings
) -> None:
    kb = migrated_database.default_knowledge_base_id
    admin_id = _ensure_admin(db_session)
    config = ChunkConfig(
        target_tokens=256,
        overlap_tokens=32,
        min_tokens=40,
        max_tokens=400,
    )
    exact = "  keep\r\ntrailing  \r\n"
    preview = PreviewService(db_session, settings=migrated_database).create(
        admin_id=admin_id,
        knowledge_base_id=kb,
        filename="exact.txt",
        content=exact.encode("utf-8"),
        media_type="text/plain",
        config=config,
    )
    uploaded = PreviewService(db_session, settings=migrated_database).consume(
        preview.id,
        admin_id=admin_id,
        expected_content_hash=preview.content_hash,
        expected_config_hash=preview.config_hash,
    )
    assert uploaded.content == exact
    assert uploaded.content.encode("utf-8") == exact.encode("utf-8")

    source = SourceDocument(
        source_type="upload",
        external_id=uploaded.external_id,
        title=uploaded.title,
        source_url=uploaded.source_url,
        content=uploaded.content,
        source_updated_at=uploaded.source_updated_at,
        metadata=dict(uploaded.metadata),
    )
    result = DefaultIngestionService.create(db_session, chunk_config=config).ingest(
        source, kb
    )
    expected_document_id = document_id_for(kb, "upload", uploaded.external_id)
    expected_revision_id = revision_id_for(
        expected_document_id, uploaded.content_hash, config.stable_hash()
    )
    assert result.document_id == expected_document_id
    assert result.revision_id == expected_revision_id
    assert result.status == "ready"

    SqlAlchemySourceContentRepository(db_session).upsert(
        document_id=result.document_id,
        content=uploaded.content,
        content_hash=uploaded.content_hash,
        encoding="utf-8",
    )
    db_session.commit()

    stored = SqlAlchemySourceContentRepository(db_session).get(result.document_id)
    assert stored is not None
    assert stored.content == exact
    assert stored.content.encode("utf-8") == exact.encode("utf-8")

    revision = db_session.get(DocumentRevision, result.revision_id)
    assert revision is not None
    assert revision.chunk_config_json is not None
    assert revision.chunk_config_json["target_tokens"] == 256
    assert revision.chunk_config_json["token_counter"] == "regex_word_v1"
    assert revision.chunk_config_hash == config.stable_hash()
