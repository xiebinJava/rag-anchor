"""Keep administrative retirement across source updates."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261130_0017"
down_revision = "20261130_0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_retirements",
        sa.Column(
            "document_id",
            sa.String(128),
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "retired_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    # Legacy revision states do not distinguish administrative retirement from
    # source removal. Keep fully retired documents out of future syncs.
    op.execute(
        """
        INSERT INTO document_retirements (document_id)
        SELECT d.id
        FROM documents AS d
        JOIN document_revisions AS r ON r.document_id = d.id
        WHERE d.active_revision_id IS NULL
        GROUP BY d.id
        HAVING bool_and(r.status = 'purged')
            OR (bool_or(r.status = 'inactive')
                AND bool_and(r.status NOT IN ('pending', 'ready', 'active')))
        """
    )


def downgrade() -> None:
    op.drop_table("document_retirements")
