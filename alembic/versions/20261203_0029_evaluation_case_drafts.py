"""Add drafts for administrator feedback review."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261203_0029"
down_revision = "20261203_0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_case_drafts",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column(
            "feedback_id",
            sa.String(128),
            sa.ForeignKey("query_feedback.id", ondelete="CASCADE"),
            unique=True,
            nullable=False,
        ),
        sa.Column(
            "reviewer_id", sa.String(128), sa.ForeignKey("admins.id"), nullable=False
        ),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("content", JSONB, nullable=False),
        sa.Column("published_version_id", sa.String(128), nullable=True),
        sa.Column("publication_digest", sa.String(64), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("evaluation_case_drafts")
