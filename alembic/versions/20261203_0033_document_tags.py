"""Store administrator-managed tags on the document identity."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "20261203_0033"
down_revision = "20261203_0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("tags", ARRAY(sa.Text()), nullable=False, server_default="{}"),
    )
    op.create_index("ix_documents_tags", "documents", ["tags"], postgresql_using="gin")


def downgrade() -> None:
    op.drop_index("ix_documents_tags", table_name="documents")
    op.drop_column("documents", "tags")
