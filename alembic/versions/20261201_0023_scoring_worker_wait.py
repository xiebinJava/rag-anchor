"""Time continuous worker unavailability for scheduled scoring jobs."""

import sqlalchemy as sa
from alembic import op

revision = "20261201_0023"
down_revision = "20261201_0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "evaluation_scoring",
        sa.Column("missing_worker_since", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("evaluation_scoring", "missing_worker_since")
