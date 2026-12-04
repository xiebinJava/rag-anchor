"""Store the database-wide automatic query pilot switches."""

import sqlalchemy as sa
from alembic import op

revision = "20261203_0030"
down_revision = "20261203_0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "query_pilot_settings",
        sa.Column(
            "knowledge_base_id",
            sa.String(128),
            sa.ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("enabled", sa.Boolean, nullable=False),
        sa.Column("epoch", sa.Integer, nullable=False),
        sa.Column("stage_version", sa.String(64), nullable=False),
        sa.Column("policy_digest", sa.String(64), nullable=True),
        sa.Column(
            "updated_by",
            sa.String(128),
            sa.ForeignKey("admins.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_table("query_pilot_settings")
