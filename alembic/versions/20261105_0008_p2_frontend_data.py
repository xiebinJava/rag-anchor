"""p2 frontend preview, source content, and chunk config persistence

Revision ID: 20261105_0008
Revises: 20261104_0007
Create Date: 2026-11-05

Adds:
- document_previews (BYTEA raw upload bytes)
- document_source_contents (exact parser input)
- knowledge_base_chunk_configs (KB default ChunkConfig)
- document_revisions.chunk_config_json (nullable; historical rows stay NULL)

Does NOT backfill historical revision configs from today's service defaults.
Existing knowledge bases are seeded with the current environment ChunkConfig.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261105_0008"
down_revision: str | None = "20261104_0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "document_revisions",
        sa.Column(
            "chunk_config_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
    )

    op.create_table(
        "document_previews",
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("admin_id", sa.String(length=128), nullable=False),
        sa.Column("knowledge_base_id", sa.String(length=128), nullable=False),
        sa.Column("filename", sa.String(length=512), nullable=False),
        sa.Column("content_bytes", sa.LargeBinary(), nullable=False),
        sa.Column("content_hash", sa.String(length=128), nullable=False),
        sa.Column("media_type", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column(
            "chunk_config_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column("chunk_config_hash", sa.String(length=128), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("committed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["admin_id"],
            ["admins.id"],
            name="fk_document_previews_admin_id",
        ),
        sa.ForeignKeyConstraint(
            ["knowledge_base_id"],
            ["knowledge_bases.id"],
            name="fk_document_previews_kb_id",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_document_previews"),
    )
    op.create_index(
        "ix_document_previews_admin_id",
        "document_previews",
        ["admin_id"],
        unique=False,
    )
    op.create_index(
        "ix_document_previews_knowledge_base_id",
        "document_previews",
        ["knowledge_base_id"],
        unique=False,
    )
    op.create_index(
        "ix_document_previews_expires_at",
        "document_previews",
        ["expires_at"],
        unique=False,
    )

    op.create_table(
        "document_source_contents",
        sa.Column("document_id", sa.String(length=128), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.String(length=128), nullable=False),
        sa.Column("encoding", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name="fk_document_source_contents_doc_id",
        ),
        sa.PrimaryKeyConstraint("document_id", name="pk_document_source_contents"),
    )

    op.create_table(
        "knowledge_base_chunk_configs",
        sa.Column("knowledge_base_id", sa.String(length=128), nullable=False),
        sa.Column(
            "config_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column("config_hash", sa.String(length=128), nullable=False),
        sa.Column("updated_by", sa.String(length=128), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["knowledge_base_id"],
            ["knowledge_bases.id"],
            name="fk_kb_chunk_configs_kb_id",
        ),
        sa.PrimaryKeyConstraint(
            "knowledge_base_id", name="pk_knowledge_base_chunk_configs"
        ),
    )

    # Seed existing knowledge bases from current environment ChunkConfig.
    # Historical document_revisions.chunk_config_json intentionally stays NULL.
    from rag_anchor.config import get_settings

    settings = get_settings()
    config = settings.chunk_config()
    payload = json.dumps(config.to_json_dict(), separators=(",", ":"), sort_keys=True)
    config_hash = config.stable_hash()
    bind = op.get_bind()
    bind.execute(
        sa.text(
            """
            INSERT INTO knowledge_base_chunk_configs (
                knowledge_base_id, config_json, config_hash, updated_by
            )
            SELECT
                kb.id,
                CAST(:config_json AS jsonb),
                :config_hash,
                'system'
            FROM knowledge_bases AS kb
            ON CONFLICT (knowledge_base_id) DO NOTHING
            """
        ),
        {"config_json": payload, "config_hash": config_hash},
    )


def downgrade() -> None:
    op.drop_table("knowledge_base_chunk_configs")
    op.drop_table("document_source_contents")
    op.drop_index("ix_document_previews_expires_at", table_name="document_previews")
    op.drop_index(
        "ix_document_previews_knowledge_base_id", table_name="document_previews"
    )
    op.drop_index("ix_document_previews_admin_id", table_name="document_previews")
    op.drop_table("document_previews")
    op.drop_column("document_revisions", "chunk_config_json")
