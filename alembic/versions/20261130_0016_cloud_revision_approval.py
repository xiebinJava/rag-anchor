"""Record cloud audience approval on the revision that was confirmed."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261130_0016"
down_revision = "20261127_0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "document_revision_inputs", sa.Column("cloud_approval_key", sa.String(64))
    )
    op.add_column(
        "document_revision_inputs", sa.Column("cloud_source_revision", sa.BigInteger())
    )

    # A document-level approval cannot prove who was approved for older revisions.
    # Retain the inputs so exact content can be confirmed again under a fresh approval.
    op.execute(
        """
        UPDATE document_revisions
        SET status = 'inactive'
        WHERE status IN ('ready', 'active')
          AND document_id IN (SELECT id FROM documents WHERE source_type = 'cloud_docs')
        """
    )
    op.execute(
        """
        UPDATE documents SET active_revision_id = NULL
        WHERE source_type = 'cloud_docs' AND active_revision_id IS NOT NULL
        """
    )
    op.execute(
        """
        UPDATE cloud_document_sources
        SET allowed = FALSE, generation = generation + 1, revoked_at = NOW(),
            check_outcome = 'revoked'
        WHERE allowed
        """
    )
    op.execute(
        "UPDATE document_imports SET preview_json = NULL "
        "WHERE preview_json = 'null'::jsonb"
    )
    # Old periodic jobs have no scope. Workers can schedule fresh jobs on demand.
    op.execute(
        """
        UPDATE jobs SET status = 'cancelled', finished_at = NOW()
        WHERE kind = 'recheck_cloud_documents' AND status = 'pending'
          AND payload_json->>'approval_key' IS NULL
        """
    )
    op.execute(
        """
        UPDATE jobs SET cancel_requested_at = COALESCE(cancel_requested_at, NOW())
        WHERE kind = 'recheck_cloud_documents' AND status = 'running'
          AND payload_json->>'approval_key' IS NULL
        """
    )


def downgrade() -> None:
    op.drop_column("document_revision_inputs", "cloud_source_revision")
    op.drop_column("document_revision_inputs", "cloud_approval_key")
