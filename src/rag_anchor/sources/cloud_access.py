"""Keep cloud access decisions consistent with document and index publication."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from rag_anchor.api.exceptions import DocumentImportError
from rag_anchor.config import Settings
from rag_anchor.db.models import (
    CloudDocumentSource,
    Document,
    DocumentRevision,
    DocumentRevisionInput,
    KnowledgeSourceBinding,
)
from rag_anchor.db.repositories import approved_cloud_revision, lock_knowledge_base
from rag_anchor.documents.ingestion import document_id_for
from rag_anchor.sources.cloud_docs import (
    CLOUD_SOURCE_TYPE,
    CloudSourceError,
    CloudTarget,
)
from rag_anchor.sources.cloud_docs_config import CloudApproval, CloudDocsSettings

if TYPE_CHECKING:
    from rag_anchor.jobs.lease import ExecutionContext

logger = logging.getLogger(__name__)
RECHECK_INTERVAL = timedelta(minutes=15)
RETRY_INTERVAL = timedelta(minutes=2)


@dataclass(frozen=True, slots=True)
class ApprovedBinding:
    id: str
    config: CloudDocsSettings
    approval: CloudApproval

    @property
    def key(self) -> str:
        return self.config.scope_key(self.approval)

    def matches(self, source: CloudDocumentSource) -> bool:
        return source.binding_id == self.id and source.approval_key == self.key

    def external_id(self, target: CloudTarget) -> str:
        identity = json.dumps([self.approval.namespace, "docx", target.object_id])
        return hashlib.sha256(identity.encode()).hexdigest()

    def document_id(self, target: CloudTarget) -> str:
        return document_id_for(
            self.approval.knowledge_base_id, CLOUD_SOURCE_TYPE, self.external_id(target)
        )

    def target(self, row: CloudDocumentSource) -> CloudTarget:
        return CloudTarget(
            object_id=row.object_id,
            node_id=row.node_id,
            url=f"https://{self.approval.share_host}/wiki/{row.node_id}",
        )


def approved_binding(
    session: Session, settings: Settings, kb_id: str
) -> ApprovedBinding | None:
    config = settings.cloud_docs
    approval = config.approval(kb_id) if config is not None else None
    if config is None or approval is None:
        return None
    rows = session.scalars(
        select(KnowledgeSourceBinding)
        .where(
            KnowledgeSourceBinding.knowledge_base_id == kb_id,
            KnowledgeSourceBinding.source_type == CLOUD_SOURCE_TYPE,
            KnowledgeSourceBinding.enabled.is_(True),
            KnowledgeSourceBinding.deleted_at.is_(None),
        )
        .execution_options(populate_existing=True)
        .limit(2)
    ).all()
    if len(rows) != 1:
        return None
    row = rows[0]
    if (row.source_space_id, row.source_root_id) != (
        approval.space_id,
        approval.root_node_id,
    ):
        return None
    return ApprovedBinding(str(row.id), config, approval)


def require_retrieval_scope(
    session: Session, settings: Settings, kb_id: str
) -> ApprovedBinding | None:
    """Apply the deployment's source scope to both public and admin retrieval."""
    config = settings.cloud_docs
    if config is None or config.approval(kb_id) is None:
        restricted = session.scalar(
            select(Document.id)
            .where(
                Document.knowledge_base_id == kb_id,
                Document.source_type == CLOUD_SOURCE_TYPE,
            )
            .limit(1)
        )
        if restricted is not None:
            raise DocumentImportError("source_access_revoked", 403)
        return None
    scope = approved_binding(session, settings, kb_id)
    wrong_active_scope = (
        scope is not None
        and session.scalar(
            select(Document.id)
            .outerjoin(
                CloudDocumentSource, CloudDocumentSource.document_id == Document.id
            )
            .outerjoin(
                DocumentRevisionInput,
                DocumentRevisionInput.revision_id == Document.active_revision_id,
            )
            .where(
                Document.knowledge_base_id == kb_id,
                Document.source_type == CLOUD_SOURCE_TYPE,
                Document.active_revision_id.is_not(None),
                or_(
                    CloudDocumentSource.document_id.is_(None),
                    CloudDocumentSource.allowed.is_(False),
                    CloudDocumentSource.binding_id != scope.id,
                    CloudDocumentSource.approval_key != scope.key,
                    DocumentRevisionInput.cloud_source_revision.is_(None),
                    DocumentRevisionInput.cloud_approval_key.is_(None),
                    DocumentRevisionInput.cloud_approval_key != scope.key,
                ),
            )
            .limit(1)
        )
        is not None
    )
    if scope is None or wrong_active_scope:
        raise DocumentImportError("source_access_revoked", 403)
    return scope


def current_source(session: Session, document_id: str) -> CloudDocumentSource | None:
    return session.get(CloudDocumentSource, document_id, populate_existing=True)


def epoch(source: CloudDocumentSource | None) -> int:
    return source.generation if source is not None else 0


def still_current(
    session: Session,
    settings: Settings,
    scope: ApprovedBinding,
    document_id: str,
    generation: int,
) -> bool:
    return (
        approved_binding(session, settings, scope.approval.knowledge_base_id) == scope
        and epoch(current_source(session, document_id)) == generation
    )


def retire_source(session: Session, row: CloudDocumentSource, now: datetime) -> None:
    row.generation += 1
    row.allowed = False
    row.revoked_at = now
    row.last_checked_at = now
    row.next_check_at = now + RECHECK_INTERVAL
    row.check_outcome = "revoked"
    session.execute(
        update(DocumentRevisionInput)
        .where(
            DocumentRevisionInput.revision_id.in_(
                select(DocumentRevision.id).where(
                    DocumentRevision.document_id == row.document_id
                )
            )
        )
        .values(cloud_approval_key=None)
    )
    session.execute(
        update(DocumentRevision)
        .where(
            DocumentRevision.document_id == row.document_id,
            DocumentRevision.status.in_(("ready", "active")),
        )
        .values(status="inactive")
    )
    session.execute(
        update(Document)
        .where(Document.id == row.document_id)
        .values(active_revision_id=None)
    )


def retire_binding(session: Session, binding_id: str, now: datetime) -> None:
    rows = session.scalars(
        select(CloudDocumentSource)
        .where(CloudDocumentSource.binding_id == binding_id)
        .execution_options(populate_existing=True)
    ).all()
    for row in rows:
        retire_source(session, row, now)


def probe(
    session: Session,
    settings: Settings,
    scope: ApprovedBinding,
    target: CloudTarget,
    generation: int,
    *,
    total_seconds: float = 12,
) -> int:
    """Check the target outside the caller's transaction and persist a definite loss."""
    with settings.cloud_docs_factory(
        scope.config, scope.approval, total_seconds=total_seconds
    ) as client:
        try:
            revision, _ = client.inspect(target)
        except CloudSourceError as exc:
            if exc.reason == "source_access_revoked":
                record_revocation(session, settings, scope, target, generation)
            raise
    return revision


def record_revocation(
    session: Session,
    settings: Settings,
    scope: ApprovedBinding,
    target: CloudTarget,
    generation: int,
    *,
    execution: ExecutionContext | None = None,
) -> None:
    # Keep a definite loss even when the caller returns a failed read or commit.
    if generation == 0:
        return
    with Session(bind=session.get_bind()) as write_session, write_session.begin():
        lock_knowledge_base(write_session, scope.approval.knowledge_base_id)
        if execution is not None:
            execution.lock_claim(write_session)
        document_id = scope.document_id(target)
        if not still_current(write_session, settings, scope, document_id, generation):
            return
        source = current_source(write_session, document_id)
        if (
            source is not None
            and scope.matches(source)
            and source.node_id == target.node_id
        ):
            retire_source(write_session, source, datetime.now(UTC))
            logger.info(
                "cloud_source_access_revoked", extra={"document_id": document_id}
            )


def require_document_access(
    session: Session,
    settings: Settings,
    document_id: str,
    revision_id: str,
    *,
    total_seconds: float = 12,
) -> None:
    document = session.get(Document, document_id)
    if document is None or document.source_type != CLOUD_SOURCE_TYPE:
        return
    kb_id = document.knowledge_base_id
    scope, source = (
        approved_binding(session, settings, kb_id),
        current_source(session, document_id),
    )
    if (
        scope is None
        or source is None
        or not source.allowed
        or not scope.matches(source)
        or approved_cloud_revision(session, revision_id, scope.key) is None
    ):
        raise DocumentImportError("source_access_revoked", 403)
    target, generation = scope.target(source), epoch(source)
    session.rollback()
    try:
        probe(session, settings, scope, target, generation, total_seconds=total_seconds)
    except CloudSourceError as exc:
        raise import_access_error(exc) from None
    lock_knowledge_base(session, kb_id)
    if not still_current(session, settings, scope, document_id, generation):
        raise DocumentImportError("source_changed", 409)


def import_access_error(exc: CloudSourceError) -> DocumentImportError:
    if exc.reason in ("source_access_revoked", "source_out_of_scope"):
        return DocumentImportError("source_access_revoked", 403)
    if exc.reason == "source_changed":
        return DocumentImportError("source_changed", 409)
    return DocumentImportError("source_unavailable", 503)
