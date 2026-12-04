"""Add the evaluation run and case stage records."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261201_0020"
down_revision = "20261201_0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_runs",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column(
            "job_id",
            sa.String(128),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "dataset_version_id",
            sa.String(128),
            sa.ForeignKey("evaluation_dataset_versions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_by_admin_id",
            sa.String(128),
            sa.ForeignKey("admins.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("submission_key", sa.String(128), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("snapshot_json", postgresql.JSONB(), nullable=False),
        sa.Column("terminal_reason", sa.String(64)),
        sa.Column("missing_worker_since", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "created_by_admin_id", "submission_key", name="uq_evaluation_submission"
        ),
    )
    op.create_table(
        "evaluation_run_cases",
        sa.Column(
            "run_id",
            sa.String(128),
            sa.ForeignKey("evaluation_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("case_id", sa.String(128), primary_key=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("retrieval_status", sa.String(16), nullable=False),
        sa.Column("retrieval_execution_id", sa.String(32)),
        sa.Column("retrieval_json", postgresql.JSONB()),
        sa.Column("generation_status", sa.String(16), nullable=False),
        sa.Column("generation_execution_id", sa.String(32)),
        sa.Column("generation_json", postgresql.JSONB()),
        sa.UniqueConstraint(
            "run_id", "position", name="uq_evaluation_run_case_position"
        ),
    )


def downgrade() -> None:
    op.drop_table("evaluation_run_cases")
    op.drop_table("evaluation_runs")
