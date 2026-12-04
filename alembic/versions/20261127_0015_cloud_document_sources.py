"""Add approved cloud document inputs and revocation state."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261127_0015"
down_revision = "20261127_0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "document_imports",
        sa.Column(
            "binding_id",
            sa.String(128),
            sa.ForeignKey("knowledge_source_bindings.id"),
        ),
    )
    op.add_column("document_imports", sa.Column("link_url", sa.Text()))
    op.add_column("document_imports", sa.Column("cloud_snapshot_json", JSONB()))
    op.create_table(
        "cloud_document_sources",
        sa.Column(
            "document_id",
            sa.String(128),
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "binding_id",
            sa.String(128),
            sa.ForeignKey("knowledge_source_bindings.id"),
            nullable=False,
        ),
        sa.Column("approval_key", sa.String(64), nullable=False),
        sa.Column("object_id", sa.String(160), nullable=False),
        sa.Column("node_id", sa.String(160), nullable=False),
        sa.Column("remote_revision", sa.BigInteger(), nullable=False),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("allowed", sa.Boolean(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_check_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("check_outcome", sa.String(32), nullable=False),
        sa.Column("check_job_id", sa.String(128)),
    )
    op.create_index(
        "ix_cloud_document_sources_binding_id", "cloud_document_sources", ["binding_id"]
    )
    op.create_index(
        "ix_cloud_document_sources_next_check_at",
        "cloud_document_sources",
        ["next_check_at"],
    )


def downgrade() -> None:
    op.drop_table("cloud_document_sources")
    op.drop_column("document_imports", "cloud_snapshot_json")
    op.drop_column("document_imports", "link_url")
    op.drop_column("document_imports", "binding_id")
