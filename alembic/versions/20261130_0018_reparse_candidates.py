"""Require explicit publication of reparsed text revisions."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261130_0018"
down_revision = "20261130_0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("document_revisions", sa.Column("reparse_id", sa.String(36)))
    op.create_unique_constraint(
        "uq_document_revisions_reparse_id", "document_revisions", ["reparse_id"]
    )
    # Existing staged text reparses shared the upload's content hash and had a
    # different configuration from the active version of that same document.
    op.execute(
        """
        WITH candidates AS (
            SELECT revision.id, row_number() OVER (
                PARTITION BY doc.id
                ORDER BY (revision.status = 'ready') DESC,
                         revision.created_at DESC, revision.id DESC
            ) AS rank
            FROM documents AS doc
            JOIN document_revisions AS active ON active.id = doc.active_revision_id
            JOIN document_revisions AS revision ON revision.document_id = doc.id
            JOIN document_source_contents AS source ON source.document_id = doc.id
            JOIN chunks AS first_chunk
              ON first_chunk.revision_id = revision.id AND first_chunk.position = 0
            WHERE doc.source_type = 'upload'
              AND active.status = 'active'
              AND revision.status IN ('ready', 'failed')
              AND revision.content_hash = active.content_hash
              AND revision.chunk_config_hash <> active.chunk_config_hash
              AND source.content_hash = active.content_hash
              AND source.encoding = 'utf-8'
              AND lower(first_chunk.metadata ->> 'filename') ~ '[.](md|markdown|txt)$'
              AND NOT EXISTS (
                  SELECT 1 FROM document_retirements AS retired
                  WHERE retired.document_id = doc.id
              )
        )
        UPDATE document_revisions AS revision
        SET reparse_id = CASE WHEN candidates.rank = 1 THEN gen_random_uuid()::text END,
            status = CASE WHEN candidates.rank = 1 THEN 'ready' ELSE 'inactive' END
        FROM candidates
        WHERE revision.id = candidates.id
          AND (candidates.rank = 1 OR revision.status = 'ready')
        """
    )


def downgrade() -> None:
    # Keep unapproved candidates out of automatic publication by older workers.
    op.execute(
        "UPDATE document_revisions SET status = 'inactive' "
        "WHERE reparse_id IS NOT NULL AND status = 'ready'"
    )
    op.drop_constraint(
        "uq_document_revisions_reparse_id", "document_revisions", type_="unique"
    )
    op.drop_column("document_revisions", "reparse_id")
