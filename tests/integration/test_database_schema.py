"""Schema and migration integration tests for PostgreSQL + pgvector."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import Engine, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from rag_anchor.config import Settings
from rag_anchor.db.bootstrap import ensure_default_knowledge_base
from rag_anchor.db.models import Document, KnowledgeBase

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
REQUIRED_TABLES = {
    "knowledge_bases",
    "documents",
    "document_revisions",
    "chunks",
    "chunk_embeddings",
    "index_versions",
}


def _run_alembic(database_url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["RAG_ANCHOR_DATABASE_URL"] = database_url
    return subprocess.run(
        ["uv", "run", "alembic", *args],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )


def test_pgvector_extension_is_available(
    engine: Engine, migrated_database: Settings
) -> None:
    with engine.connect() as connection:
        exists = connection.execute(
            text("SELECT extname FROM pg_extension WHERE extname = 'vector'")
        ).scalar_one_or_none()
    assert exists == "vector"


def test_migration_creates_required_tables(
    engine: Engine, migrated_database: Settings
) -> None:
    inspector = inspect(engine)
    assert REQUIRED_TABLES.issubset(set(inspector.get_table_names()))


def test_repeat_migration_is_idempotent(migrated_database: Settings) -> None:
    first = _run_alembic(migrated_database.database_url, "upgrade", "head")
    second = _run_alembic(migrated_database.database_url, "upgrade", "head")
    assert first.returncode == 0
    assert second.returncode == 0


def test_documents_unique_constraint_on_kb_source_external(
    db_session: Session,
) -> None:
    db_session.add(
        Document(
            id="doc-1",
            knowledge_base_id="default",
            source_type="local",
            external_id="readme.md",
            title="Readme",
            source_url="file://readme.md",
        )
    )
    db_session.commit()

    db_session.add(
        Document(
            id="doc-2",
            knowledge_base_id="default",
            source_type="local",
            external_id="readme.md",
            title="Readme duplicate",
            source_url="file://readme.md",
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_documents_have_no_status_column(
    engine: Engine, migrated_database: Settings
) -> None:
    inspector = inspect(engine)
    column_names = {column["name"] for column in inspector.get_columns("documents")}
    assert "status" not in column_names
    assert "active_revision_id" in column_names


def test_knowledge_bases_have_nullable_active_index_pointer(
    engine: Engine, migrated_database: Settings
) -> None:
    inspector = inspect(engine)
    columns = {
        column["name"]: column for column in inspector.get_columns("knowledge_bases")
    }
    assert "active_index_version_id" in columns
    assert columns["active_index_version_id"]["nullable"] is True


def test_chunk_embeddings_have_vector_column_and_unique_index_chunk(
    engine: Engine, migrated_database: Settings
) -> None:
    inspector = inspect(engine)
    columns = {column["name"] for column in inspector.get_columns("chunk_embeddings")}
    assert "vector" in columns
    assert "index_version_id" in columns

    unique = {
        tuple(constraint["column_names"])
        for constraint in inspector.get_unique_constraints("chunk_embeddings")
    }
    assert ("index_version_id", "chunk_id") in unique


def test_document_revisions_and_index_versions_have_chunk_config_hash(
    engine: Engine, migrated_database: Settings
) -> None:
    inspector = inspect(engine)
    revision_columns = {
        column["name"] for column in inspector.get_columns("document_revisions")
    }
    index_columns = {
        column["name"] for column in inspector.get_columns("index_versions")
    }
    chunk_columns = {column["name"] for column in inspector.get_columns("chunks")}
    assert "chunk_config_hash" in revision_columns
    assert "chunk_config_hash" in index_columns
    assert "token_count" in chunk_columns


def test_default_knowledge_base_bootstrap_is_idempotent(db_session: Session) -> None:
    first = ensure_default_knowledge_base(db_session)
    second = ensure_default_knowledge_base(db_session)
    db_session.commit()

    assert first.id == "default"
    assert second.id == "default"
    count = len(
        db_session.scalars(
            select(KnowledgeBase).where(KnowledgeBase.id == "default")
        ).all()
    )
    assert count == 1
