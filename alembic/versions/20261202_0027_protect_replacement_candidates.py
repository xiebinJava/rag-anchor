"""Keep replacement candidates out of unscoped builds by older workers."""

from alembic import op

revision = "20261202_0027"
down_revision = "20261202_0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "UPDATE document_revisions SET status = 'replacement_ready' "
        "WHERE status = 'ready' AND replacement_base_revision_id IS NOT NULL"
    )


def downgrade() -> None:
    # The older worker must never see an unapproved candidate as ordinary ready.
    op.execute(
        "UPDATE document_revisions SET status = 'inactive' "
        "WHERE status = 'replacement_ready'"
    )
