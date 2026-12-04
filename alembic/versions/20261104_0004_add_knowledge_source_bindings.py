"""add knowledge_source_bindings

Revision ID: 20261104_0004
Revises: 20261104_0003
Create Date: 2026-11-04

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261104_0004"
down_revision: str | None = "20261104_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "knowledge_source_bindings",
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("knowledge_base_id", sa.String(length=128), nullable=False),
        sa.Column("source_type", sa.String(length=64), nullable=False),
        sa.Column("source_space_id", sa.String(length=512), nullable=False),
        sa.Column("source_root_id", sa.String(length=512), nullable=True),
        sa.Column(
            "enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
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
            ["knowledge_base_id"],
            ["knowledge_bases.id"],
            name="fk_knowledge_source_bindings_knowledge_base_id",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_knowledge_source_bindings"),
    )
    op.create_index(
        "ix_knowledge_source_bindings_knowledge_base_id",
        "knowledge_source_bindings",
        ["knowledge_base_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_knowledge_source_bindings_knowledge_base_id",
        table_name="knowledge_source_bindings",
    )
    op.drop_table("knowledge_source_bindings")
