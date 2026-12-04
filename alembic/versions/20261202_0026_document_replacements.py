"""Bind replacement imports and ready revisions to the version being updated."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261202_0026"
down_revision = "20261202_0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "document_imports", sa.Column("replacement_target_json", JSONB, nullable=True)
    )
    op.add_column(
        "document_revisions",
        sa.Column("replacement_base_revision_id", sa.String(128), nullable=True),
    )
    op.execute(
        "UPDATE document_imports "
        "SET replacement_target_json = receipt_json -> '_replacement_target', "
        "receipt_json = receipt_json - '_replacement_target' "
        "WHERE jsonb_typeof(receipt_json -> '_replacement_target') = 'object'"
    )

    op.execute(
        "UPDATE document_imports "
        "SET replacement_target_json = chunk_config_json -> '_replacement_target', "
        "chunk_config_json = chunk_config_json - '_replacement_target' "
        "WHERE discarded_at IS NOT NULL AND replacement_target_json IS NULL "
        "AND jsonb_typeof(chunk_config_json -> '_replacement_target') = 'object'"
    )


def downgrade() -> None:
    # Take job row locks before import row locks, as the parser does.
    op.execute(
        """
        UPDATE jobs AS j
        SET status = 'cancelled', finished_at = now(),
            cancel_requested_at = COALESCE(j.cancel_requested_at, now()),
            worker_id = NULL, lease_expires_at = NULL, run_after = NULL
        FROM document_imports AS i
        WHERE i.job_id = j.id AND i.replacement_target_json IS NOT NULL
          AND (i.receipt_json IS NULL OR i.receipt_json = 'null'::jsonb)
          AND j.status IN ('pending', 'running')
        """
    )
    # Old publishers would consider these drafts eligible for an ordinary
    # rebuild. Keep their source and chunks as history when removing the guard.
    op.execute(
        "UPDATE document_revisions SET status = 'inactive' "
        "WHERE status = 'ready' AND replacement_base_revision_id IS NOT NULL"
    )
    op.execute(
        "UPDATE document_imports SET discarded_at = COALESCE(discarded_at, now()), "
        "content_bytes = NULL, preview_json = NULL, preview_fingerprint = NULL, "
        "searchable_pdf_bytes = NULL, searchable_pdf_sha256 = NULL, "
        # Preserve the target of the cancelled record without creating a receipt.
        "chunk_config_json = jsonb_set(chunk_config_json, '{_replacement_target}', "
        "replacement_target_json) "
        "WHERE replacement_target_json IS NOT NULL "
        "AND (receipt_json IS NULL OR receipt_json = 'null'::jsonb)"
    )
    # Older readers ignore extra receipt fields. Restore the target on upgrade.
    op.execute(
        "UPDATE document_imports "
        "SET receipt_json = jsonb_set(receipt_json, '{_replacement_target}', "
        "replacement_target_json) "
        "WHERE replacement_target_json IS NOT NULL "
        "AND jsonb_typeof(receipt_json) = 'object'"
    )
    # Keep version-specific inputs in the existing table so upgrading again
    # restores reparse support without changing published revision identities.
    op.drop_column("document_revisions", "replacement_base_revision_id")
    op.drop_column("document_imports", "replacement_target_json")
