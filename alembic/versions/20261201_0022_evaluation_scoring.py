"""Store scoring batches and their independent jobs."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261201_0022"
down_revision = "20261201_0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_scoring",
        sa.Column(
            "job_id",
            sa.String(128),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "run_id",
            sa.String(128),
            sa.ForeignKey("evaluation_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("config_key", sa.String(64), nullable=False),
        sa.Column("config_json", postgresql.JSONB(), nullable=False),
        sa.Column("scores_json", postgresql.JSONB(), nullable=False),
    )
    op.create_index("ix_evaluation_scoring_run_id", "evaluation_scoring", ["run_id"])


def downgrade() -> None:
    op.drop_index("ix_evaluation_scoring_run_id", table_name="evaluation_scoring")
    op.drop_table("evaluation_scoring")
