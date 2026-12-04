"""Schema migration checks for P2 frontend data layer."""

from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

import pytest
from sqlalchemy import Engine, inspect, text
from sqlalchemy.orm import Session

from rag_anchor.config import Settings, get_settings
from rag_anchor.db.models import DocumentRevision
from rag_anchor.documents.chunk_config import ChunkConfig

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]

P2_TABLES = {
    "document_previews",
    "document_source_contents",
    "knowledge_base_chunk_configs",
}

REVISION_REQUIRED_COLUMNS = {
    "id",
    "document_id",
    "content_hash",
    "chunk_config_hash",
    "status",
    "source_updated_at",
    "created_at",
    "chunk_config_json",
}

PREVIEW_REQUIRED_COLUMNS = {
    "id",
    "admin_id",
    "knowledge_base_id",
    "filename",
    "content_bytes",
    "content_hash",
    "media_type",
    "status",
    "chunk_config_json",
    "chunk_config_hash",
    "expires_at",
    "created_at",
    "committed_at",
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


def test_migration_creates_p2_persistence_surfaces(
    engine: Engine, migrated_database: Settings
) -> None:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert P2_TABLES.issubset(tables)

    revision_cols = {col["name"] for col in inspector.get_columns("document_revisions")}
    assert REVISION_REQUIRED_COLUMNS.issubset(revision_cols)
    # Existing columns remain intact.
    assert "chunk_config_hash" in revision_cols
    assert "content_hash" in revision_cols

    preview_cols = {col["name"] for col in inspector.get_columns("document_previews")}
    assert PREVIEW_REQUIRED_COLUMNS.issubset(preview_cols)

    preview_content = next(
        col
        for col in inspector.get_columns("document_previews")
        if col["name"] == "content_bytes"
    )
    # BYTEA maps to LargeBinary / BYTEA
    assert (
        "BYTEA" in str(preview_content["type"]).upper()
        or "LARGEBINARY" in str(preview_content["type"]).upper()
    )

    source_cols = {
        col["name"] for col in inspector.get_columns("document_source_contents")
    }
    assert {
        "document_id",
        "content",
        "content_hash",
        "encoding",
        "created_at",
        "updated_at",
    }.issubset(source_cols)

    kb_cfg_cols = {
        col["name"] for col in inspector.get_columns("knowledge_base_chunk_configs")
    }
    assert {
        "knowledge_base_id",
        "config_json",
        "config_hash",
        "updated_by",
        "updated_at",
    }.issubset(kb_cfg_cols)


def test_historical_revision_json_stays_null_after_migration(
    db_session: Session, migrated_database: Settings, engine: Engine
) -> None:
    """Existing revision rows must not be backfilled with today's service defaults."""

    kb_id = migrated_database.default_knowledge_base_id
    # Insert a revision-shaped row the way pre-migration data looked: hash only.
    db_session.execute(
        text(
            """
            INSERT INTO documents (
                id, knowledge_base_id, source_type, external_id, title, source_url
            ) VALUES (
                'doc-pre-mig', :kb, 'local_file', 'pre.md', 'Pre', 'file://pre.md'
            )
            ON CONFLICT DO NOTHING
            """
        ),
        {"kb": kb_id},
    )
    db_session.execute(
        text(
            """
            INSERT INTO document_revisions (
                id, document_id, content_hash, chunk_config_hash, status
            ) VALUES (
                'rev-pre-mig', 'doc-pre-mig', 'hash-content', :cfg_hash, 'ready'
            )
            ON CONFLICT (id) DO NOTHING
            """
        ),
        {"cfg_hash": "b" * 64},
    )
    db_session.commit()

    # Re-run head migration — must remain idempotent and not fabricate JSON.
    _run_alembic(migrated_database.database_url, "upgrade", "head")

    row = db_session.get(DocumentRevision, "rev-pre-mig")
    assert row is not None
    assert row.chunk_config_hash == "b" * 64
    assert row.chunk_config_json is None

    # Today's service defaults must not rewrite that historical null.
    today = get_settings().chunk_config()
    assert today.stable_hash() != "b" * 64
    db_session.refresh(row)
    assert row.chunk_config_json is None


def test_migration_seeds_existing_knowledge_bases_with_env_chunk_config(
    engine: Engine, migrated_database: Settings
) -> None:
    """``20261105_0008`` upgrade must seed KB configs for KBs that already exist.

    Uses engine only (no ``db_session`` truncate) and a downgrade/upgrade cycle so
    the assertion observes migration seed rows, not a repository upsert.
    """

    kb_id = f"kb-seed-{uuid.uuid4().hex[:12]}"
    expected = migrated_database.chunk_config()
    expected_hash = expected.stable_hash()
    expected_json = expected.to_json_dict()

    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    INSERT INTO knowledge_bases (id, name, status)
                    VALUES (:id, :name, 'active')
                    """
                ),
                {"id": kb_id, "name": f"Seed Probe {kb_id}"},
            )

        # Re-run the P2 migration so its INSERT…SELECT seed covers the probe KB.
        _run_alembic(migrated_database.database_url, "downgrade", "20261104_0007")
        _run_alembic(migrated_database.database_url, "upgrade", "head")

        with engine.connect() as connection:
            row = (
                connection.execute(
                    text(
                        """
                    SELECT config_hash, config_json
                    FROM knowledge_base_chunk_configs
                    WHERE knowledge_base_id = :id
                    """
                    ),
                    {"id": kb_id},
                )
                .mappings()
                .one()
            )

        assert row["config_hash"] == expected_hash
        assert dict(row["config_json"]) == expected_json
        assert (
            ChunkConfig(
                target_tokens=int(row["config_json"]["target_tokens"]),
                overlap_tokens=int(row["config_json"]["overlap_tokens"]),
                min_tokens=int(row["config_json"]["min_tokens"]),
                max_tokens=int(row["config_json"]["max_tokens"]),
            ).stable_hash()
            == expected_hash
        )
    finally:
        # Leave the shared test DB at head for later fixtures/tests.
        _run_alembic(migrated_database.database_url, "upgrade", "head")
        with engine.begin() as connection:
            connection.execute(
                text(
                    "DELETE FROM knowledge_base_chunk_configs "
                    "WHERE knowledge_base_id = :id"
                ),
                {"id": kb_id},
            )
            connection.execute(
                text("DELETE FROM knowledge_bases WHERE id = :id"),
                {"id": kb_id},
            )
