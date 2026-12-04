"""Administrator feedback endpoints."""

from __future__ import annotations

from collections.abc import Callable, Generator
from datetime import UTC, datetime
from typing import Annotated, Literal, Self, cast

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.api.admin import ADMIN_NOT_FOUND_RESPONSE, ADMIN_UNAUTHORIZED_RESPONSE
from rag_anchor.api.errors import ValidationErrorData
from rag_anchor.api.evaluation import import_error_response
from rag_anchor.api.exceptions import DocumentImportError
from rag_anchor.api.response import ResponseResult, ensure_trace_id
from rag_anchor.config import Settings
from rag_anchor.db.models import Admin, EvaluationCaseDraft, QueryFeedback
from rag_anchor.evaluation.dataset_import import EvaluationImportError
from rag_anchor.evaluation.datasets import EvaluationAccess
from rag_anchor.feedback import QueryFeedbackService
from rag_anchor.feedback_drafts import (
    DraftContent,
    DraftPublication,
    DraftView,
    FeedbackDrafts,
    PublishDraft,
)
from rag_anchor.feedback_receipts import (
    MAX_ANSWER,
    MAX_RECEIPT,
    EvidenceIdentity,
    FeedbackClaims,
    FeedbackReceipts,
    InvalidFeedbackReceipt,
    answer_digest,
)

Category = Literal["incomplete", "incorrect", "bad_citation", "false_refusal", "other"]
FeedbackStatus = Literal["pending", "acknowledged", "draft", "dismissed", "published"]
_ID = Annotated[str, Path(min_length=1, max_length=128)]
ERRORS: dict[int | str, dict[str, object]] = {
    **ADMIN_UNAUTHORIZED_RESPONSE,
    **ADMIN_NOT_FOUND_RESPONSE,
    403: {"model": ResponseResult[dict[str, str]], "description": "Source access lost"},
    409: {"model": ResponseResult[dict[str, str]], "description": "Feedback conflict"},
    422: {
        "model": ResponseResult[ValidationErrorData],
        "description": "Invalid feedback",
    },
    503: {"model": ResponseResult[dict[str, str]], "description": "Source unavailable"},
}


class FeedbackSubmission(BaseModel):
    receipt: str = Field(min_length=1, max_length=MAX_RECEIPT)
    question: str = Field(min_length=1, max_length=2000)
    answer: str | None = Field(max_length=MAX_ANSWER)
    no_answer: bool
    rating: Literal["useful", "issue"]
    categories: list[Category] = Field(default_factory=list[Category], max_length=5)
    note: str = Field(default="", max_length=1000)
    expected_revision: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validate_rating(self) -> Self:
        if bool(self.categories) != (self.rating == "issue"):
            raise ValueError("Issue feedback requires at least one category")
        if len(self.categories) != len(set(self.categories)):
            raise ValueError("Duplicate feedback category")
        return self


class FeedbackData(BaseModel):
    id: str
    trace_id: str
    knowledge_base_id: str
    rating: Literal["useful", "issue"]
    categories: list[Category]
    status: FeedbackStatus
    review_revision: int
    created_at: datetime


class FeedbackDetail(FeedbackData):
    question: str
    answer: str | None
    no_answer: bool
    note: str
    index_id: str
    draft_id: str | None = None
    citations: list[EvidenceIdentity] = Field(default_factory=list[EvidenceIdentity])
    document_ids: list[str] | None = None


class FeedbackPage(BaseModel):
    items: list[FeedbackData]
    total: int
    offset: int
    limit: int


class FeedbackReview(BaseModel):
    action: Literal["dismiss", "create_draft"]
    expected_revision: int = Field(ge=1)


class DraftData(DraftContent):
    id: str
    feedback_id: str
    revision: int
    published_version_id: str | None
    requires_reannotation: bool = False
    document_ids: list[str] | None = None


class DraftPatch(DraftContent):
    expected_revision: int = Field(ge=1)


def _draft_data(view: DraftView) -> DraftData:
    row = view.row
    return DraftData(
        id=row.id,
        feedback_id=row.feedback_id,
        revision=row.revision,
        published_version_id=row.published_version_id,
        requires_reannotation=view.requires_reannotation,
        document_ids=list(view.document_ids) if view.document_ids else None,
        **view.content.model_dump(),
    )


def _session(request: Request) -> Session:
    return cast(Session, request.state.db_session)


def reply[T](request: Request, data: T) -> ResponseResult[T]:
    return ResponseResult(
        code=10000, msg="success", trace_id=ensure_trace_id(request), data=data
    )


def create_feedback_router(
    require_admin: Callable[..., Generator[Admin, None, None]],
    settings: Settings,
    session_factory: sessionmaker[Session],
    receipts: FeedbackReceipts | None,
) -> APIRouter:
    access = EvaluationAccess(session_factory, settings)
    router = APIRouter(prefix="/api/v1/admin", tags=["query-feedback"])

    @router.put(
        "/query-feedback/{trace_id}",
        response_model=ResponseResult[FeedbackData],
        summary="Submit verified feedback for an administrator answer",
        responses=ERRORS,
    )
    def submit(
        request: Request,
        trace_id: _ID,
        body: FeedbackSubmission,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[FeedbackData]:
        if not settings.query_feedback_enabled or receipts is None:
            raise DocumentImportError("feedback_disabled", 409)
        try:
            claims = receipts.parse(body.receipt)
        except InvalidFeedbackReceipt:
            raise DocumentImportError("feedback_receipt_invalid", 409) from None
        if (
            claims.trace_id != trace_id
            or claims.admin_id != admin.id
            or claims.result_digest
            != answer_digest(body.question, body.answer, body.no_answer)
        ):
            raise DocumentImportError("feedback_receipt_mismatch", 409)
        session = _session(request)
        row = QueryFeedbackService(session, access).submit(
            claims,
            question=body.question,
            answer=body.answer,
            no_answer=body.no_answer,
            rating=body.rating,
            categories=sorted(body.categories),
            note=body.note.strip(),
            expected_revision=body.expected_revision,
        )
        data = FeedbackData.model_validate(row, from_attributes=True)
        session.commit()
        return reply(request, data)

    @router.get(
        "/query-feedback",
        response_model=ResponseResult[FeedbackPage],
        summary="List the administrator's answer feedback",
        responses=ERRORS,
    )
    def list_feedback(
        request: Request,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        trace_id: Annotated[str | None, Query(max_length=128)] = None,
        knowledge_base_id: Annotated[str | None, Query(max_length=128)] = None,
        status: FeedbackStatus | None = None,
        rating: Literal["useful", "issue"] | None = None,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[FeedbackPage]:
        session = _session(request)
        cond = [
            QueryFeedback.admin_id == admin.id,
            QueryFeedback.expires_at > datetime.now(UTC),
        ]
        for column, value in (
            (QueryFeedback.trace_id, trace_id),
            (QueryFeedback.knowledge_base_id, knowledge_base_id),
            (QueryFeedback.status, status),
            (QueryFeedback.rating, rating),
        ):
            if value is not None:
                cond.append(column == value)
        total = session.scalar(
            select(func.count()).select_from(QueryFeedback).where(*cond)
        )
        rows = session.scalars(
            select(QueryFeedback)
            .where(*cond)
            .order_by(QueryFeedback.created_at.desc(), QueryFeedback.id.desc())
            .offset(offset)
            .limit(limit)
        )
        return reply(
            request,
            FeedbackPage(
                items=[
                    FeedbackData.model_validate(row, from_attributes=True)
                    for row in rows
                ],
                total=total or 0,
                offset=offset,
                limit=limit,
            ),
        )

    @router.get(
        "/query-feedback/{feedback_id}",
        response_model=ResponseResult[FeedbackDetail],
        summary="Read feedback after checking its source evidence",
        responses=ERRORS,
    )
    def get_feedback(
        request: Request,
        feedback_id: _ID,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[FeedbackDetail]:
        session = _session(request)
        row = QueryFeedbackService(session, access).get(admin.id, feedback_id)
        data = FeedbackDetail.model_validate(row, from_attributes=True)
        data.draft_id = session.scalar(
            select(EvaluationCaseDraft.id).where(
                EvaluationCaseDraft.feedback_id == row.id
            )
        )
        claims = FeedbackClaims.from_storage(row.claims_json)
        data.document_ids = list(claims.document_ids) if claims.document_ids else None
        by_chunk = {ref.chunk_id: ref for ref in claims.evidence}
        data.citations = [by_chunk[chunk_id] for chunk_id in claims.citations]
        return reply(request, data)

    @router.post(
        "/query-feedback/{feedback_id}/review",
        response_model=ResponseResult[DraftData | None],
        responses=ERRORS,
    )
    def review_feedback(
        request: Request,
        feedback_id: _ID,
        body: FeedbackReview,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[DraftData | None]:
        if not settings.query_feedback_enabled:
            raise DocumentImportError("feedback_disabled", 409)
        session = _session(request)
        draft = FeedbackDrafts(QueryFeedbackService(session, access)).review(
            admin.id, feedback_id, body.action, body.expected_revision
        )
        result = reply(request, _draft_data(draft) if draft is not None else None)
        session.commit()
        return result

    @router.get(
        "/evaluation/case-drafts/{draft_id}",
        response_model=ResponseResult[DraftData],
        responses=ERRORS,
    )
    def get_draft(
        request: Request,
        draft_id: _ID,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[DraftData]:
        drafts = FeedbackDrafts(QueryFeedbackService(_session(request), access))
        return reply(request, _draft_data(drafts.get(admin.id, draft_id)))

    @router.patch(
        "/evaluation/case-drafts/{draft_id}",
        response_model=ResponseResult[DraftData],
        responses=ERRORS,
    )
    def edit_draft(
        request: Request,
        draft_id: _ID,
        body: DraftPatch,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[DraftData]:
        if not settings.query_feedback_enabled:
            raise DocumentImportError("feedback_disabled", 409)
        session = _session(request)
        drafts = FeedbackDrafts(QueryFeedbackService(session, access))
        draft = drafts.edit(
            admin.id,
            draft_id,
            body.expected_revision,
            DraftContent.model_validate(body.model_dump()),
        )
        data = _draft_data(draft)
        session.commit()
        return reply(request, data)

    @router.post(
        "/evaluation/case-drafts/{draft_id}/publish",
        response_model=ResponseResult[DraftPublication],
        responses=ERRORS,
    )
    def publish_draft(
        request: Request,
        draft_id: _ID,
        body: PublishDraft,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[DraftPublication] | JSONResponse:
        if not settings.query_feedback_enabled:
            raise DocumentImportError("feedback_disabled", 409)
        session = _session(request)
        try:
            published = FeedbackDrafts(QueryFeedbackService(session, access)).publish(
                admin.id, draft_id, body
            )
        except EvaluationImportError as exc:
            session.rollback()
            return import_error_response(request, exc)
        session.commit()
        return reply(request, published)

    return router
