"""Review verified feedback and atomically append it to an evaluation dataset."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, StringConstraints, TypeAdapter
from sqlalchemy import func, select

from rag_anchor.api.exceptions import DocumentImportError, ResourceNotFoundError
from rag_anchor.db.models import (
    Chunk,
    ChunkEmbedding,
    EvaluationCaseDraft,
    EvaluationDataset,
    EvaluationDatasetVersion,
    QueryFeedback,
)
from rag_anchor.evaluation.dataset_import import (
    DatasetCaseInput,
    EvidenceRequirement,
    ParsedDataset,
    normalize_evidence,
)
from rag_anchor.evaluation.datasets import (
    Annotation,
    BoundDatasetCase,
    EvaluationDatasets,
)
from rag_anchor.feedback import QueryFeedbackService, evidence_annotations
from rag_anchor.feedback_receipts import FeedbackClaims
from rag_anchor.fingerprints import canonical_digest

_Anchor = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]


class DraftEvidence(BaseModel):
    expected_document: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=512)
    ]
    evidence_anchor: _Anchor
    equivalent_anchors: list[_Anchor] = Field(
        default_factory=list[_Anchor], max_length=4
    )


class DraftContent(BaseModel):
    question: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]
    reference: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=8000)
    ] = ""
    expected_no_answer: bool | None = None
    evidence: list[DraftEvidence] = Field(
        default_factory=list[DraftEvidence], max_length=5
    )

    def to_case(self, case_id: str, source_row: int) -> DatasetCaseInput:
        if not self.question or self.expected_no_answer is None:
            raise DocumentImportError("feedback_draft_incomplete", 409)
        if self.expected_no_answer:
            if self.reference or self.evidence:
                raise DocumentImportError("feedback_draft_incomplete", 409)
        elif (
            not self.reference
            or not self.evidence
            or any(
                not group.expected_document
                or not group.evidence_anchor
                or any(not anchor for anchor in group.equivalent_anchors)
                for group in self.evidence
            )
        ):
            raise DocumentImportError("feedback_draft_incomplete", 409)
        anchors = [
            (group.expected_document, normalize_evidence(anchor))
            for group in self.evidence
            for anchor in (group.evidence_anchor, *group.equivalent_anchors)
        ]
        if len(set(anchors)) != len(anchors):
            raise DocumentImportError("feedback_draft_duplicate_anchor", 409)
        first = self.evidence[0] if self.evidence else None
        return DatasetCaseInput(
            case_id=case_id,
            source_row=source_row,
            user_input=self.question,
            reference=self.reference or None,
            expected_document=first.expected_document if first else None,
            evidence_anchor=first.evidence_anchor if first else None,
            equivalent_anchors=tuple(first.equivalent_anchors) if first else (),
            expected_no_answer=self.expected_no_answer,
            additional_evidence=tuple(
                EvidenceRequirement(**group.model_dump(), source_column=number)
                for number, group in enumerate(self.evidence[1:], 2)
            ),
        )


_DRAFT_ANNOTATIONS = TypeAdapter(tuple[Annotation, ...])


def _saved_annotations(draft: EvaluationCaseDraft) -> set[Annotation] | None:
    refs = draft.content.get("annotation_refs")
    if refs is None and any(
        group.get("expected_document")
        or group.get("evidence_anchor")
        or any(group.get("equivalent_anchors", ()))
        for group in draft.content.get("evidence", ())
    ):
        return None
    return set(_DRAFT_ANNOTATIONS.validate_python(refs or ()))


@dataclass(frozen=True, slots=True)
class DraftView:
    row: EvaluationCaseDraft
    content: DraftContent
    requires_reannotation: bool = False
    document_ids: tuple[str, ...] | None = None

    @classmethod
    def current(cls, row: EvaluationCaseDraft, feedback: QueryFeedback) -> DraftView:
        return cls(
            row,
            DraftContent.model_validate(row.content),
            document_ids=FeedbackClaims.from_storage(feedback.claims_json).document_ids,
        )


class PublishDraft(BaseModel):
    expected_draft_revision: int = Field(ge=1)
    dataset_id: str = Field(min_length=1, max_length=128)
    base_version_id: str = Field(min_length=1, max_length=128)


class DraftPublication(BaseModel):
    version_id: str
    case_id: str


class FeedbackDrafts:
    def __init__(self, feedback: QueryFeedbackService) -> None:
        self.feedback = feedback
        self.session = feedback.session
        self.datasets = EvaluationDatasets(feedback.session, feedback.access)

    def review(
        self,
        admin_id: str,
        feedback_id: str,
        action: Literal["dismiss", "create_draft"],
        expected_revision: int,
    ) -> DraftView | None:
        if action == "create_draft":
            existing_id = self.session.scalar(
                select(EvaluationCaseDraft.id).where(
                    EvaluationCaseDraft.feedback_id == feedback_id
                )
            )
            if existing_id is not None:
                draft = self.get(admin_id, existing_id)
                feedback = self.session.get_one(QueryFeedback, feedback_id)
                if feedback.status == "draft":
                    return draft
                raise DocumentImportError("feedback_changed", 409)
        self.feedback.get(admin_id, feedback_id)  # Also takes the library lock.
        row = self._lock_feedback(feedback_id)
        if row.status == "draft" and action == "create_draft":
            current = self.session.scalar(
                select(EvaluationCaseDraft).where(
                    EvaluationCaseDraft.feedback_id == row.id
                )
            )
            if current is not None and current.revision == 1:
                return DraftView.current(current, row)
            # Check existing annotation permissions outside locks on the next request.
            raise DocumentImportError("feedback_changed", 409)
        if row.status == "dismissed" and action == "dismiss":
            return None
        if row.status != "pending" or row.review_revision != expected_revision:
            raise DocumentImportError("feedback_changed", 409)
        row.review_revision += 1
        row.updated_at = datetime.now(UTC)
        if action == "dismiss":
            row.status = "dismissed"
            return None
        row.status = "draft"
        draft = EvaluationCaseDraft(
            id=uuid4().hex,
            feedback_id=row.id,
            reviewer_id=admin_id,
            revision=1,
            content=DraftContent(question=row.question).model_dump(mode="json"),
        )
        self.session.add(draft)
        self.session.flush()
        return DraftView.current(draft, row)

    def get(self, admin_id: str, draft_id: str) -> DraftView:
        draft, row = self._read(admin_id, draft_id)
        refs = _saved_annotations(draft)
        revision = draft.revision
        kb_id = row.knowledge_base_id
        prepared = self.feedback.access.prepare_readable(kb_id, tuple(refs or ()))
        feedback = self.feedback.get(admin_id, row.id)
        draft = self._lock_draft(draft_id)
        if draft.revision != revision:
            raise DocumentImportError("feedback_changed", 409)
        if refs is None:
            # Legacy drafts can be edited again without disclosing unbound text.
            return DraftView(
                draft,
                DraftContent(question=feedback.question),
                True,
                FeedbackClaims.from_storage(feedback.claims_json).document_ids,
            )
        if self.feedback.access.verify_readable(self.session, kb_id, prepared) != refs:
            raise ResourceNotFoundError("draft evidence unavailable")
        return DraftView.current(draft, feedback)

    def edit(
        self,
        admin_id: str,
        draft_id: str,
        expected_revision: int,
        content: DraftContent,
    ) -> DraftView:
        _, row = self._read(admin_id, draft_id)
        titles = {
            group.expected_document
            for group in content.evidence
            if group.expected_document
        }
        if any(
            not group.expected_document
            and (group.evidence_anchor or any(group.equivalent_anchors))
            for group in content.evidence
        ):
            raise DocumentImportError("feedback_draft_incomplete", 409)
        kb_id = row.knowledge_base_id
        claims = FeedbackClaims.from_storage(row.claims_json)
        refs = self.datasets.draft_annotations(kb_id, titles, claims.document_ids)
        prepared = self.feedback.access.prepare_readable(kb_id, tuple(refs))
        feedback = self.feedback.get(admin_id, row.id)
        draft = self._lock_draft(draft_id)
        if feedback.status != "draft" or draft.revision != expected_revision:
            raise DocumentImportError("feedback_changed", 409)
        if self.feedback.access.verify_readable(self.session, kb_id, prepared) != refs:
            raise ResourceNotFoundError("draft evidence unavailable")
        self._verify_published(kb_id, refs)
        draft.content = {
            **content.model_dump(mode="json"),
            "annotation_refs": [
                asdict(ref)
                for ref in sorted(
                    refs, key=lambda ref: (ref.document_id, ref.revision_id)
                )
            ],
        }
        draft.revision += 1
        return DraftView.current(draft, feedback)

    def publish(
        self, admin_id: str, draft_id: str, body: PublishDraft
    ) -> DraftPublication:
        draft, feedback = self._read(admin_id, draft_id)
        digest = canonical_digest(body.model_dump())
        case_id = f"fb_{feedback.id}"
        if draft.publication_digest is not None:
            view = self.get(admin_id, draft_id)
            if view.requires_reannotation:
                raise ResourceNotFoundError("draft evidence unavailable")
            replay = self._replay(view.row, digest, case_id)
            assert replay is not None
            return replay
        if draft.revision != body.expected_draft_revision:
            raise DocumentImportError("feedback_changed", 409)

        base = self.datasets.get_version(body.dataset_id, body.base_version_id)
        kb_id = feedback.knowledge_base_id
        if kb_id != base.source_knowledge_base_id:
            raise DocumentImportError("feedback_dataset_scope_mismatch", 409)
        old_cases = tuple(
            BoundDatasetCase.model_validate(case) for case in base.cases_json
        )
        if len(old_cases) >= self.feedback.access.settings.evaluation_max_cases:
            raise DocumentImportError("evaluation_import_limit", 413)
        if any(case.case_id == case_id for case in old_cases):
            raise DocumentImportError("feedback_changed", 409)
        case = DraftContent.model_validate(draft.content).to_case(
            case_id,
            max((item.source_row for item in old_cases), default=1) + 1,
        )
        claims = FeedbackClaims.from_storage(feedback.claims_json)
        case.document_ids = claims.document_ids
        inherited = evidence_annotations(self.session, claims.evidence)
        draft_refs = _saved_annotations(draft)
        if draft_refs is None:
            raise DocumentImportError("feedback_draft_incomplete", 409)
        required = set(inherited).union(
            draft_refs, *(case.access_refs() for case in old_cases)
        )
        prepared = self.feedback.access.prepare_readable(kb_id, tuple(required))

        # Binding the new question takes the library lock after probing its sources.
        (bound,) = self.datasets.bind(kb_id, ParsedDataset((case,), ()))
        if set(bound.annotation_refs()) != draft_refs:
            raise DocumentImportError("source_changed", 409)
        allowed = self.feedback.access.verify_readable(self.session, kb_id, prepared)
        if allowed != required:
            raise DocumentImportError("source_access_revoked", 403)
        self._verify_published(
            kb_id, {ref for old in old_cases for ref in old.annotation_refs()}
        )

        dataset = self.session.get(
            EvaluationDataset, body.dataset_id, with_for_update=True
        )
        if dataset is None:
            raise ResourceNotFoundError("evaluation dataset not found")
        locked_feedback = self._lock_feedback(feedback.id)
        locked_draft = self._lock_draft(draft_id)
        replay = self._replay(locked_draft, digest, case_id)
        if replay is not None:
            return replay
        latest = self.session.scalar(
            select(func.max(EvaluationDatasetVersion.version_number)).where(
                EvaluationDatasetVersion.dataset_id == dataset.id
            )
        )
        if latest != base.version_number:
            raise DocumentImportError("feedback_dataset_changed", 409)
        if (
            locked_feedback.status != "draft"
            or locked_draft.revision != body.expected_draft_revision
        ):
            raise DocumentImportError("feedback_changed", 409)
        version = self.datasets.add_version(
            dataset.id,
            kb_id,
            (
                *old_cases,
                bound.model_copy(
                    update={
                        "access_dependencies": tuple(
                            dict.fromkeys((*bound.access_dependencies, *inherited))
                        ),
                    }
                ),
            ),
        )
        locked_draft.publication_digest = digest
        locked_draft.published_version_id = version.id
        locked_draft.revision += 1
        locked_feedback.status = "published"
        locked_feedback.review_revision += 1
        locked_feedback.updated_at = datetime.now(UTC)
        return DraftPublication(version_id=version.id, case_id=case_id)

    def _read(
        self, admin_id: str, draft_id: str
    ) -> tuple[EvaluationCaseDraft, QueryFeedback]:
        rows = self.session.execute(
            select(EvaluationCaseDraft, QueryFeedback)
            .join(QueryFeedback, QueryFeedback.id == EvaluationCaseDraft.feedback_id)
            .where(
                EvaluationCaseDraft.id == draft_id,
                QueryFeedback.admin_id == admin_id,
                QueryFeedback.expires_at > datetime.now(UTC),
            )
        ).one_or_none()
        if rows is None:
            raise ResourceNotFoundError("evaluation draft not found")
        return rows[0], rows[1]

    def _lock_feedback(self, feedback_id: str) -> QueryFeedback:
        row = self.session.get(
            QueryFeedback, feedback_id, with_for_update=True, populate_existing=True
        )
        if row is None or row.expires_at <= datetime.now(UTC):
            raise ResourceNotFoundError("feedback not found")
        return row

    def _lock_draft(self, draft_id: str) -> EvaluationCaseDraft:
        draft = self.session.get(
            EvaluationCaseDraft, draft_id, with_for_update=True, populate_existing=True
        )
        if draft is None:
            raise ResourceNotFoundError("evaluation draft not found")
        return draft

    def _verify_published(self, kb_id: str, refs: set[Annotation]) -> None:
        if not refs:
            return
        library, scope = self.feedback.access.source(self.session, kb_id)
        revisions = set(
            self.session.scalars(
                select(Chunk.revision_id)
                .join(ChunkEmbedding, ChunkEmbedding.chunk_id == Chunk.id)
                .where(
                    ChunkEmbedding.index_version_id == library.active_index_version_id,
                    Chunk.revision_id.in_({ref.revision_id for ref in refs}),
                )
                .distinct()
            )
        )
        if any(
            ref.revision_id not in revisions
            or self.feedback.access.proof(
                self.session, kb_id, ref, scope, require_active_revision=True
            )
            is None
            for ref in refs
        ):
            raise DocumentImportError("source_changed", 409)

    @staticmethod
    def _replay(
        draft: EvaluationCaseDraft, digest: str, case_id: str
    ) -> DraftPublication | None:
        if draft.publication_digest is None:
            return None
        if draft.publication_digest != digest or draft.published_version_id is None:
            raise DocumentImportError("feedback_changed", 409)
        return DraftPublication(version_id=draft.published_version_id, case_id=case_id)
