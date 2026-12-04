"""Persist opt-in same-library question conversations and turns."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261203_0031"
down_revision = "20261203_0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ask_conversations",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column(
            "admin_id",
            sa.String(128),
            sa.ForeignKey("admins.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("client_conversation_id", sa.String(128), nullable=False),
        sa.Column(
            "knowledge_base_id",
            sa.String(128),
            sa.ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("title", sa.String(128), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "admin_id", "client_conversation_id", name="uq_ask_conversation_client"
        ),
    )
    op.create_index(
        "ix_ask_conversations_expires_at", "ask_conversations", ["expires_at"]
    )
    op.create_table(
        "ask_turns",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.String(128),
            sa.ForeignKey("ask_conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("client_turn_id", sa.String(128), nullable=False),
        sa.Column("sequence", sa.Integer, nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("question", sa.Text, nullable=False),
        sa.Column("standalone_question", sa.Text, nullable=True),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("trace_id", sa.String(128), nullable=False),
        sa.Column("index_id", sa.String(128), nullable=True),
        sa.Column("evidence", JSONB, nullable=False),
        sa.Column("context_evidence", JSONB, nullable=False),
        sa.Column("context_turn_ids", JSONB, nullable=False),
        sa.Column("result_json", JSONB, nullable=True),
        sa.Column("failure", sa.String(64), nullable=True),
        sa.Column("execution_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "conversation_id", "client_turn_id", name="uq_ask_turn_client"
        ),
        sa.UniqueConstraint("conversation_id", "sequence", name="uq_ask_turn_sequence"),
    )


def downgrade() -> None:
    op.drop_table("ask_turns")
    op.drop_table("ask_conversations")
