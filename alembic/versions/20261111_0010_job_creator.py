"""persist the admin who enqueued each job

Revision ID: 20261111_0010
Revises: 20261105_0009
Create Date: 2026-11-11

Existing jobs remain without attribution because their initiating admin cannot
be reconstructed reliably from the available records.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261111_0010"
down_revision: str | None = "20261105_0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "jobs",
        sa.Column("created_by_admin_id", sa.String(length=128), nullable=True),
    )
    op.create_foreign_key(
        "fk_jobs_created_by_admin_id_admins",
        "jobs",
        "admins",
        ["created_by_admin_id"],
        ["id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_jobs_created_by_admin_id_admins",
        "jobs",
        type_="foreignkey",
    )
    op.drop_column("jobs", "created_by_admin_id")
