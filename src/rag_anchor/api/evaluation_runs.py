"""Protected evaluation preflight and run endpoints."""

from __future__ import annotations

from collections.abc import Callable, Generator
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.api.admin import (
    ADMIN_NOT_FOUND_RESPONSE,
    ADMIN_UNAUTHORIZED_RESPONSE,
    ADMIN_VALIDATION_RESPONSE,
)
from rag_anchor.api.evaluation import EvaluationPage
from rag_anchor.api.response import ResponseResult, ValidationIssue, ensure_trace_id
from rag_anchor.config import Settings
from rag_anchor.db.models import Admin
from rag_anchor.evaluation.comparison import EvaluationComparison, compare_runs
from rag_anchor.evaluation.datasets import EvaluationAccess
from rag_anchor.evaluation.history import (
    EvaluationEvidence,
    list_evaluation_runs,
    read_evaluation_evidence,
)
from rag_anchor.evaluation.retrieval_strategy import RetrievalStrategy
from rag_anchor.evaluation.runs import (
    AvailableEvaluationCase,
    EvaluationRunData,
    EvaluationRunReceipt,
    EvaluationSubmission,
    RestrictedEvaluationCase,
    submit_evaluation,
    visible_run,
)
from rag_anchor.evaluation.scoring import submit_scoring
from rag_anchor.evaluation.scoring_models import ScoringReceipt, ScoringSubmission
from rag_anchor.evaluation.snapshot import (
    EvaluationInput,
    Identifier,
    prepare_evaluation,
)
from rag_anchor.jobs.models import JobStatus
from rag_anchor.providers.identity import ModelEvidenceCoverage


class EvaluationIssue(BaseModel):
    reason: str
    errors: list[ValidationIssue] | None = None


class EvaluationPreflight(BaseModel):
    preflight_digest: str
    dataset_id: str
    dataset_version_id: str
    knowledge_base_id: str
    index_id: str
    case_count: int
    document_count: int
    chunk_configs: list[str]
    embedding_model: str
    embedding_dimensions: int
    embedding_build_evidence: ModelEvidenceCoverage
    answer_model: str
    uses_remote_models: bool
    top_k: int
    candidate_k: int
    retrieval_strategy: RetrievalStrategy = "direct"


class EvaluationCasesPage(
    EvaluationPage[AvailableEvaluationCase | RestrictedEvaluationCase]
):
    run: EvaluationRunData


ERRORS: dict[int | str, dict[str, object]] = {
    **ADMIN_UNAUTHORIZED_RESPONSE,
    **ADMIN_VALIDATION_RESPONSE,
    **ADMIN_NOT_FOUND_RESPONSE,
    **{
        status: {"model": ResponseResult[EvaluationIssue], "description": description}
        for status, description in [
            (403, "Evaluation source access is revoked"),
            (409, "Evaluation prerequisites or the submitted snapshot changed"),
            (503, "A required source or Worker is unavailable"),
        ]
    },
}


def evaluation_access(request: Request) -> EvaluationAccess:
    factory: sessionmaker[Session] = request.app.state.session_factory
    settings: Settings = request.app.state.settings
    return EvaluationAccess(factory, settings)


def evaluation_result[T](request: Request, data: T) -> ResponseResult[T]:
    return ResponseResult(
        code=10000, msg="success", trace_id=ensure_trace_id(request), data=data
    )


def create_evaluation_run_router(
    require_admin: Callable[..., Generator[Admin, None, None]],
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/admin/evaluation", tags=["evaluation"])

    @router.post(
        "/preflight",
        summary="Verify the dataset version and published evaluation corpus",
        response_model=ResponseResult[EvaluationPreflight],
        responses=ERRORS,
    )
    def preflight(
        request: Request,
        body: EvaluationInput,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[EvaluationPreflight]:
        access = evaluation_access(request)
        prepared = prepare_evaluation(request.state.db_session, access, body)
        snapshot = prepared.snapshot
        corpus = snapshot.corpus
        return evaluation_result(
            request,
            EvaluationPreflight(
                preflight_digest=snapshot.digest(),
                dataset_id=body.dataset_id,
                dataset_version_id=body.dataset_version_id,
                knowledge_base_id=body.knowledge_base_id,
                index_id=corpus.index_id,
                case_count=len(prepared.cases),
                document_count=len(corpus.documents),
                chunk_configs=sorted(
                    {doc.chunk_config_hash for doc in corpus.documents}
                ),
                embedding_model=corpus.embedding_model,
                embedding_dimensions=corpus.dimensions,
                embedding_build_evidence=corpus.embedding_build_evidence,
                answer_model=snapshot.answer_model,
                top_k=body.top_k,
                candidate_k=body.candidate_k,
                retrieval_strategy=body.retrieval_strategy,
                uses_remote_models=(
                    access.settings.embedding_provider != "fake"
                    or access.settings.answer_provider != "fake"
                ),
            ),
        )

    @router.post(
        "/runs",
        status_code=202,
        summary="Submit a verified evaluation to the compatible Worker queue",
        response_model=ResponseResult[EvaluationRunReceipt],
        responses=ERRORS,
    )
    def start_run(
        request: Request,
        body: EvaluationSubmission,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[EvaluationRunReceipt]:
        receipt = submit_evaluation(
            request.state.db_session,
            evaluation_access(request),
            admin.id,
            body,
            ensure_trace_id(request),
        )
        return evaluation_result(request, receipt)

    @router.get(
        "/runs",
        summary="List accessible evaluation runs with filters",
        response_model=ResponseResult[EvaluationPage[EvaluationRunData]],
        responses=ERRORS,
    )
    def runs_list(
        request: Request,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        dataset_id: Identifier | None = None,
        knowledge_base_id: Identifier | None = None,
        status: JobStatus | None = None,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[EvaluationPage[EvaluationRunData]]:
        items, total = list_evaluation_runs(
            request.state.db_session,
            evaluation_access(request),
            offset=offset,
            limit=limit,
            dataset_id=dataset_id,
            knowledge_base_id=knowledge_base_id,
            status=status,
        )
        return evaluation_result(
            request,
            EvaluationPage[EvaluationRunData](
                items=items,
                total=total,
                offset=offset,
                limit=limit,
            ),
        )

    @router.get(
        "/runs/{run_id}",
        summary="Read the evaluation Job and its progress",
        response_model=ResponseResult[EvaluationRunData],
        responses=ERRORS,
    )
    def run_detail(
        request: Request,
        run_id: str,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[EvaluationRunData]:
        view = visible_run(request.state.db_session, evaluation_access(request), run_id)
        return evaluation_result(request, view.summary())

    @router.post(
        "/runs/{run_id}/scoring",
        summary="Queue RAGAS scoring for a completed evaluation run",
        response_model=ResponseResult[ScoringReceipt],
        status_code=202,
        responses=ERRORS,
    )
    def score_run(
        request: Request,
        run_id: str,
        body: ScoringSubmission,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ScoringReceipt]:
        receipt = submit_scoring(
            request.state.db_session,
            evaluation_access(request),
            run_id,
            admin.id,
            ensure_trace_id(request),
            body.previous_job_id,
        )
        return evaluation_result(request, receipt)

    @router.get(
        "/runs/{run_id}/cases",
        summary="Read the evaluated cases and consistent run progress",
        response_model=ResponseResult[EvaluationCasesPage],
        responses=ERRORS,
    )
    def run_cases(
        request: Request,
        run_id: str,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[EvaluationCasesPage]:
        view = visible_run(request.state.db_session, evaluation_access(request), run_id)
        return evaluation_result(
            request,
            EvaluationCasesPage(
                items=view.cases[offset : offset + limit],
                total=len(view.cases),
                offset=offset,
                limit=limit,
                run=view.summary(),
            ),
        )

    @router.get(
        "/runs/{run_id}/evidence",
        summary="Resolve one saved evidence chunk under current source access",
        response_model=ResponseResult[EvaluationEvidence],
        responses=ERRORS,
    )
    def evidence(
        request: Request,
        run_id: str,
        case_id: Identifier,
        chunk_id: Identifier,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[EvaluationEvidence]:
        data = read_evaluation_evidence(
            request.state.db_session,
            evaluation_access(request),
            run_id,
            case_id,
            chunk_id,
        )
        return evaluation_result(request, data)

    @router.get(
        "/compare",
        summary="Compare two runs and report controlled configuration differences",
        response_model=ResponseResult[EvaluationComparison],
        responses=ERRORS,
    )
    def compare(
        request: Request,
        baseline_run_id: Identifier,
        candidate_run_id: Identifier,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[EvaluationComparison]:
        data = compare_runs(
            request.state.db_session,
            evaluation_access(request),
            baseline_run_id,
            candidate_run_id,
        )
        return evaluation_result(request, data)

    return router
