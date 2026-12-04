"""Persistence and authorization for explicitly shared administrator answers."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.api.exceptions import DocumentImportError, ResourceNotFoundError
from rag_anchor.db.models import (
    Chunk,
    DocumentRevision,
    EvaluationCaseDraft,
    IndexVersion,
    QueryFeedback,
)
from rag_anchor.evaluation.datasets import (
    Annotation,
    EvaluationAccess,
    scoped_document_annotations,
)
from rag_anchor.feedback_receipts import EvidenceIdentity, FeedbackClaims


def evidence_annotations(
    session: Session, references: Sequence[EvidenceIdentity]
) -> tuple[Annotation, ...]:
    if not references:
        return ()
    rows = session.execute(
        select(Chunk.id, DocumentRevision)
        .join(DocumentRevision, DocumentRevision.id == Chunk.revision_id)
        .where(Chunk.id.in_({ref.chunk_id for ref in references}))
    )
    revisions = {chunk_id: revision for chunk_id, revision in rows}
    annotations: set[Annotation] = set()
    for ref in references:
        revision = revisions.get(ref.chunk_id)
        if (
            revision is None
            or revision.id != ref.revision_id
            or revision.document_id != ref.document_id
        ):
            raise ResourceNotFoundError("feedback evidence unavailable")
        annotations.add(
            Annotation(revision.document_id, revision.id, revision.content_hash)
        )
    return tuple(
        sorted(annotations, key=lambda ref: (ref.document_id, ref.revision_id))
    )


class QueryFeedbackService:
    def __init__(self, session: Session, access: EvaluationAccess) -> None:
        self.session = session
        self.access = access

    def check_evidence(self, claims: FeedbackClaims) -> tuple[Annotation, ...]:
        index = self.session.get(IndexVersion, claims.index_id)
        if index is None or index.knowledge_base_id != claims.knowledge_base_id:
            raise ResourceNotFoundError("feedback answer unavailable")
        refs = evidence_annotations(self.session, claims.evidence)
        kb_id = claims.knowledge_base_id
        selected = set(claims.document_ids or ())
        scope_refs: dict[str, Annotation] = {}
        if selected:
            kb, _ = self.access.source(self.session, kb_id)
            scope_refs = scoped_document_annotations(self.session, kb, selected)
        required = tuple(dict.fromkeys((*refs, *scope_refs.values())))
        allowed = self.access.readable(self.session, kb_id, required)
        if allowed != set(required):
            raise ResourceNotFoundError("feedback evidence unavailable")
        if selected:
            kb, _ = self.access.source(self.session, kb_id)
            if scoped_document_annotations(self.session, kb, selected) != scope_refs:
                raise DocumentImportError("source_changed", 409)
        return refs

    def get(self, admin_id: str, feedback_id: str) -> QueryFeedback:
        feedback = self.session.scalar(
            select(QueryFeedback).where(
                QueryFeedback.id == feedback_id,
                QueryFeedback.admin_id == admin_id,
                QueryFeedback.expires_at > datetime.now(UTC),
            )
        )
        if feedback is None:
            raise ResourceNotFoundError("feedback not found")
        self.check_evidence(FeedbackClaims.from_storage(feedback.claims_json))
        feedback = self.session.scalar(
            select(QueryFeedback)
            .where(
                QueryFeedback.id == feedback_id,
                QueryFeedback.expires_at > datetime.now(UTC),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if feedback is None or feedback.expires_at <= datetime.now(UTC):
            raise ResourceNotFoundError("feedback not found")
        return feedback

    def submit(
        self,
        claims: FeedbackClaims,
        *,
        question: str,
        answer: str | None,
        no_answer: bool,
        rating: str,
        categories: list[str],
        note: str,
        expected_revision: int | None,
    ) -> QueryFeedback:
        # The first proof pass performs remote I/O outside transaction locks. The
        # final pass takes the library lock before selecting or creating feedback.
        self.check_evidence(claims)
        row = self.session.scalar(
            select(QueryFeedback)
            .where(
                QueryFeedback.admin_id == claims.admin_id,
                QueryFeedback.trace_id == claims.trace_id,
            )
            .with_for_update()
        )
        now = datetime.now(UTC)
        status = "acknowledged" if rating == "useful" else "pending"
        if row is None:
            if expected_revision is not None:
                raise DocumentImportError("feedback_changed", 409)
            row = QueryFeedback(
                id=uuid4().hex,
                admin_id=claims.admin_id,
                trace_id=claims.trace_id,
                knowledge_base_id=claims.knowledge_base_id,
                index_id=claims.index_id,
                claims_json=claims.to_storage(),
                question=question,
                answer=answer,
                no_answer=no_answer,
                rating=rating,
                categories=categories,
                note=note,
                status=status,
                review_revision=1,
                created_at=now,
                updated_at=now,
                expires_at=now + timedelta(days=90),
            )
            self.session.add(row)
        elif row.expires_at <= now:
            raise ResourceNotFoundError("feedback not found")
        elif (row.rating, row.categories, row.note) != (rating, categories, note):
            if row.status not in {"acknowledged", "pending"} or (
                expected_revision != row.review_revision
            ):
                raise DocumentImportError("feedback_changed", 409)
            row.rating, row.categories, row.note = rating, categories, note
            row.status = status
            row.review_revision += 1
            row.updated_at = now
        self.session.flush()
        return row


def purge_expired_feedback(
    session: Session, now: datetime, *, limit: int = 100
) -> None:
    # Skip active reviews and bound worker time even when cleanup has a backlog.
    rows = session.scalars(
        select(QueryFeedback)
        .where(QueryFeedback.expires_at <= now, QueryFeedback.status != "purged")
        .order_by(QueryFeedback.expires_at, QueryFeedback.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    for row in rows:
        if row.status != "published":
            session.delete(row)
            continue
        draft = session.scalar(
            select(EvaluationCaseDraft)
            .where(EvaluationCaseDraft.feedback_id == row.id)
            .with_for_update()
        )
        if draft is not None:
            draft.content = {}
        row.status = "purged"
        row.question = ""
        row.answer = None
        row.note = ""
        row.claims_json = {}
        row.categories = []
        row.updated_at = now
