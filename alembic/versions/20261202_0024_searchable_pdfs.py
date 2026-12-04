"""Store verified searchable copies separately from original PDF inputs."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261202_0024"
down_revision = "20261201_0023"
branch_labels = None
depends_on = None

_TABLES = ("document_imports", "document_revision_inputs")
_PAIR = (
    "(searchable_pdf_bytes IS NULL AND searchable_pdf_sha256 IS NULL) OR "
    "(file_format = 'pdf' AND searchable_pdf_bytes IS NOT NULL "
    "AND searchable_pdf_sha256 IS NOT NULL "
    "AND octet_length(searchable_pdf_bytes) BETWEEN 5 AND 20971520 "
    "AND searchable_pdf_sha256 ~ '^[a-f0-9]{64}$')"
)


def upgrade() -> None:
    for table in _TABLES:
        op.add_column(table, sa.Column("searchable_pdf_bytes", sa.LargeBinary()))
        op.add_column(table, sa.Column("searchable_pdf_sha256", sa.String(64)))
        op.create_check_constraint(
            op.f(f"ck_{table}_searchable_pdf_pair"), table, _PAIR
        )


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.drop_constraint(
            op.f(f"ck_{table}_searchable_pdf_pair"), table, type_="check"
        )
        op.drop_column(table, "searchable_pdf_sha256")
        op.drop_column(table, "searchable_pdf_bytes")
