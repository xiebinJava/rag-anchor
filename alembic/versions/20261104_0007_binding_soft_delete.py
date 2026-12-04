"""soft-delete knowledge_source_bindings for sync_runs FK safety

Revision ID: 20261104_0007
Revises: 20261104_0006
Create Date: 2026-11-04

Binding PUT replace used to DELETE rows. After a sync_run references a binding,
that hard delete fails the non-null FK. Soft-delete keeps historical binding rows
so sync_runs.binding_id remains valid.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261104_0007"
down_revision: str | None = "20261104_0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "knowledge_source_bindings",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_knowledge_source_bindings_deleted_at",
        "knowledge_source_bindings",
        ["deleted_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_knowledge_source_bindings_deleted_at",
        table_name="knowledge_source_bindings",
    )
    op.drop_column("knowledge_source_bindings", "deleted_at")
