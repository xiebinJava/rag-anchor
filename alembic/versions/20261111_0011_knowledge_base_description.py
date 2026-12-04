"""add knowledge-base descriptions and generated numeric IDs

Revision ID: 20261111_0011
Revises: 20261111_0010
Create Date: 2026-11-11

Existing knowledge-base IDs are preserved. New IDs are allocated from a
PostgreSQL sequence seeded after existing numeric IDs.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261111_0011"
down_revision: str | None = "20261111_0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "knowledge_bases",
        sa.Column(
            "description",
            sa.Text(),
            server_default=sa.text("''"),
            nullable=False,
        ),
    )
    op.execute("CREATE SEQUENCE knowledge_base_id_seq AS BIGINT START WITH 1")
    op.execute(
        """
        SELECT setval(
            'knowledge_base_id_seq',
            GREATEST(
                COALESCE(
                    MAX(
                        CASE
                            WHEN id ~ '^[0-9]+$'
                                 AND id::numeric < 9223372036854775807
                            THEN id::numeric::bigint
                        END
                    ),
                    0
                ) + 1,
                1
            ),
            false
        )
        FROM knowledge_bases
        """
    )


def downgrade() -> None:
    op.execute("DROP SEQUENCE knowledge_base_id_seq")
    op.drop_column("knowledge_bases", "description")
