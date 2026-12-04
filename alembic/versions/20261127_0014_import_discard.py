"""Record when an administrator discards an import."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261127_0014"
down_revision = "20261127_0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "document_imports", sa.Column("discarded_at", sa.DateTime(timezone=True))
    )


def downgrade() -> None:
    op.drop_column("document_imports", "discarded_at")
