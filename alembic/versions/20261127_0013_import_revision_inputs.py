"""Keep the original imported input with each document revision."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261127_0013"
down_revision = "20261127_0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("document_imports", sa.Column("receipt_json", JSONB))
    op.create_table(
        "document_revision_inputs",
        sa.Column("revision_id", sa.String(128), primary_key=True),
        sa.Column("file_format", sa.String(16), nullable=False),
        sa.Column("content_bytes", sa.LargeBinary(), nullable=False),
        sa.Column("source_digest", sa.String(64), nullable=False),
        sa.Column("parser_version", sa.String(128), nullable=False),
        sa.Column("normalized_json", JSONB, nullable=False),
        sa.ForeignKeyConstraint(
            ["revision_id"], ["document_revisions.id"], ondelete="CASCADE"
        ),
    )


def downgrade() -> None:
    op.drop_table("document_revision_inputs")
    op.drop_column("document_imports", "receipt_json")
