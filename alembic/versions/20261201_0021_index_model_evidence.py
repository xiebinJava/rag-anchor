"""Record the identity coverage of actual embedding batches per index."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261201_0021"
down_revision = "20261201_0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("index_versions", sa.Column("embedding_evidence", postgresql.JSONB()))


def downgrade() -> None:
    op.drop_column("index_versions", "embedding_evidence")
