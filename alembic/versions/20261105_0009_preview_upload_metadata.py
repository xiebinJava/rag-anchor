"""persist preview title and source_url metadata

Revision ID: 20261105_0009
Revises: 20261105_0008
Create Date: 2026-11-05

Adds nullable title/source_url on document_previews so create-time metadata
survives through commit when the client does not re-send them.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261105_0009"
down_revision: str | None = "20261105_0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "document_previews",
        sa.Column("title", sa.String(length=512), nullable=True),
    )
    op.add_column(
        "document_previews",
        sa.Column("source_url", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("document_previews", "source_url")
    op.drop_column("document_previews", "title")
