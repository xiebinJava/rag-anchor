"""Store explicit feedback about a verified administrator answer."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261203_0028"
down_revision = "20261202_0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "query_feedback",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column(
            "admin_id",
            sa.String(128),
            sa.ForeignKey("admins.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("trace_id", sa.String(128), nullable=False),
        sa.Column(
            "knowledge_base_id",
            sa.String(128),
            sa.ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("index_id", sa.String(128), nullable=False),
        sa.Column("claims_json", JSONB, nullable=False),
        sa.Column("question", sa.Text, nullable=False),
        sa.Column("answer", sa.Text, nullable=True),
        sa.Column("no_answer", sa.Boolean, nullable=False),
        sa.Column("rating", sa.String(16), nullable=False),
        sa.Column("categories", JSONB, nullable=False),
        sa.Column("note", sa.Text, nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("review_revision", sa.Integer, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "admin_id", "trace_id", name="uq_query_feedback_admin_trace"
        ),
    )
    op.create_index("ix_query_feedback_expires_at", "query_feedback", ["expires_at"])
    op.create_index(
        "ix_query_feedback_admin_status",
        "query_feedback",
        ["admin_id", "status", "created_at"],
    )


def downgrade() -> None:
    op.drop_table("query_feedback")
