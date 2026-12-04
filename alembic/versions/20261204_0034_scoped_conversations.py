"""Persist immutable conversation scope and fence legacy turn writers."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "20261204_0034"
down_revision = "20261203_0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ask_conversations", sa.Column("document_ids", ARRAY(sa.String(128))))
    for table in ("ask_conversations", "ask_turns"):
        op.add_column(
            table,
            sa.Column(
                "scope_kind", sa.String(16), nullable=False, server_default="whole"
            ),
        )
    op.create_check_constraint(
        op.f("ck_ask_conversations_document_scope"),
        "ask_conversations",
        "(scope_kind = 'whole' AND document_ids IS NULL) OR "
        "(scope_kind = 'documents' AND document_ids IS NOT NULL "
        "AND cardinality(document_ids) BETWEEN 1 AND 50)",
    )
    op.create_unique_constraint(
        "uq_ask_conversation_scope", "ask_conversations", ["id", "scope_kind"]
    )
    op.create_foreign_key(
        "fk_ask_turn_conversation_scope",
        "ask_turns",
        "ask_conversations",
        ["conversation_id", "scope_kind"],
        ["id", "scope_kind"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM ask_conversations WHERE scope_kind = 'documents')
            THEN
                RAISE EXCEPTION 'Cannot downgrade while scoped conversations exist';
            END IF;
        END
        $$;
        """
    )
    op.drop_constraint(
        "fk_ask_turn_conversation_scope", "ask_turns", type_="foreignkey"
    )
    op.drop_constraint("uq_ask_conversation_scope", "ask_conversations", type_="unique")
    op.drop_constraint(
        op.f("ck_ask_conversations_document_scope"), "ask_conversations", type_="check"
    )
    op.drop_column("ask_turns", "scope_kind")
    op.drop_column("ask_conversations", "scope_kind")
    op.drop_column("ask_conversations", "document_ids")
