"""Add schedules, run checkpoints and durable cloud sync request identities."""

import sqlalchemy as sa
from alembic import op

revision = "20261203_0032"
down_revision = "20261203_0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "cloud_document_sources",
        sa.Column("sync_managed_at", sa.DateTime(timezone=True)),
    )
    op.add_column(
        "cloud_document_sources", sa.Column("sync_active_revision_id", sa.String(128))
    )
    op.add_column(
        "cloud_document_sources", sa.Column("sync_remote_revision", sa.BigInteger())
    )
    op.create_table(
        "cloud_sync_schedules",
        sa.Column(
            "binding_id",
            sa.String(128),
            sa.ForeignKey("knowledge_source_bindings.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("approval_key", sa.String(64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("adopt_existing", sa.Boolean(), nullable=False),
        sa.Column("interval_minutes", sa.Integer(), nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True)),
        sa.Column("last_success_at", sa.DateTime(timezone=True)),
        sa.Column("blocked_until", sa.DateTime(timezone=True)),
        sa.Column("paused_reason", sa.String(64)),
        sa.Column(
            "active_job_id",
            sa.String(128),
            sa.ForeignKey("jobs.id", ondelete="SET NULL"),
        ),
    )
    op.create_index(
        "ix_cloud_sync_schedules_next_run_at", "cloud_sync_schedules", ["next_run_at"]
    )
    op.create_table(
        "cloud_sync_run_items",
        sa.Column(
            "run_id",
            sa.String(128),
            sa.ForeignKey("sync_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("object_id", sa.String(160), primary_key=True),
        sa.Column("document_id", sa.String(128), nullable=False),
        sa.Column("revision_id", sa.String(128)),
        sa.Column("base_active_revision_id", sa.String(128)),
        sa.Column("remote_revision", sa.BigInteger()),
        sa.Column("source_generation", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("index_version_id", sa.String(128)),
        sa.Column("phase_reason", sa.String(64)),
    )
    op.create_table(
        "cloud_sync_requests",
        sa.Column(
            "admin_id",
            sa.String(128),
            sa.ForeignKey("admins.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "binding_id",
            sa.String(128),
            sa.ForeignKey("knowledge_source_bindings.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("client_request_id", sa.String(128), primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column(
            "job_id",
            sa.String(128),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_cloud_sync_requests_created_at", "cloud_sync_requests", ["created_at"]
    )
    op.create_index(
        "uq_cloud_sync_active_binding",
        "jobs",
        [sa.text("(payload_json ->> 'binding_id')")],
        unique=True,
        postgresql_where=sa.text(
            "kind = 'sync_cloud_documents' AND status IN ('pending', 'running')"
        ),
    )


def downgrade() -> None:
    op.drop_index("uq_cloud_sync_active_binding", table_name="jobs")
    op.drop_table("cloud_sync_requests")
    op.drop_table("cloud_sync_run_items")
    op.drop_table("cloud_sync_schedules")
    op.drop_column("cloud_document_sources", "sync_remote_revision")
    op.drop_column("cloud_document_sources", "sync_active_revision_id")
    op.drop_column("cloud_document_sources", "sync_managed_at")
