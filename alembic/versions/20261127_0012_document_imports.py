"""Add temporary, worker-backed document imports."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261127_0012"
down_revision = "20261111_0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_imports",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column("job_id", sa.String(128), nullable=False, unique=True),
        sa.Column("admin_id", sa.String(128), nullable=False),
        sa.Column("knowledge_base_id", sa.String(128), nullable=False),
        sa.Column("request_key", sa.String(128), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("file_format", sa.String(16), nullable=False),
        sa.Column("filename", sa.String(512), nullable=False),
        sa.Column("title", sa.String(512), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("content_bytes", sa.LargeBinary()),
        sa.Column("chunk_config_json", JSONB, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("preview_json", JSONB),
        sa.Column("preview_fingerprint", sa.String(64)),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["admin_id"], ["admins.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["knowledge_base_id"], ["knowledge_bases.id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint("admin_id", "knowledge_base_id", "request_key"),
    )
    op.create_index(
        "ix_document_imports_expires_at", "document_imports", ["expires_at"]
    )


def downgrade() -> None:
    op.drop_table("document_imports")
