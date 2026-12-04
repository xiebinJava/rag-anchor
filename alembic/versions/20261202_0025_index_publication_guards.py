"""Record revision staging time and the provider configuration of new indexes."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_0025"
down_revision = "20261202_0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "document_revisions",
        sa.Column("staged_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "index_versions",
        sa.Column("embedding_provider_fingerprint", sa.String(64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("index_versions", "embedding_provider_fingerprint")
    op.drop_column("document_revisions", "staged_at")
