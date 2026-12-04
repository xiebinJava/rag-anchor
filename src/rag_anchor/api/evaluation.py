"""Admin API for importing and reading evaluation datasets."""

from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from rag_anchor.api.admin import (
    ADMIN_NOT_FOUND_RESPONSE,
    ADMIN_UNAUTHORIZED_RESPONSE,
    read_upload_capped,
)
from rag_anchor.api.errors import (
    CODE_SUCCESS,
    CODE_VALIDATION_ERROR,
    ValidationErrorData,
    ValidationIssue,
)
from rag_anchor.api.response import ResponseResult, ensure_trace_id
from rag_anchor.config import Settings
from rag_anchor.db.models import Admin, EvaluationDataset, EvaluationDatasetVersion
from rag_anchor.evaluation.dataset_import import (
    DatasetCaseInput,
    EvaluationImportError,
    ImportIssue,
    ParsedDataset,
    parse_dataset,
    template_csv,
)
from rag_anchor.evaluation.datasets import (
    BoundDatasetCase,
    EvaluationAccess,
    EvaluationDatasets,
)
from rag_anchor.rag.document_scope import DocumentScope

DATASET_PATH = "/api/v1/admin/evaluation/datasets"


class EvaluationImportErrorData(ValidationErrorData):
    valid_case_count: int = 0


class DatasetCasePreview(DatasetCaseInput):
    document_ids: DocumentScope | None = Field(
        default=None, exclude_if=lambda document_ids: document_ids is None
    )
    status: Literal["available"] = "available"


class DatasetTemplateData(BaseModel):
    filename: str
    content: str


class DatasetPreviewData(BaseModel):
    case_count: int
    cases: list[DatasetCasePreview]


class RestrictedCaseData(BaseModel):
    case_id: str
    status: Literal["restricted"] = "restricted"
    reason: Literal["source_unavailable"] = "source_unavailable"


class EvaluationVersionData(BaseModel):
    id: str
    dataset_id: str
    version_number: int
    source_knowledge_base_id: str
    content_digest: str
    case_count: int
    created_at: datetime


class EvaluationDatasetData(BaseModel):
    id: str
    name: str
    created_at: datetime
    latest_version: EvaluationVersionData


class EvaluationPage[T](BaseModel):
    items: list[T]
    total: int
    offset: int
    limit: int


class SourceAccessErrorData(BaseModel):
    reason: str


_READ_ERRORS: dict[int | str, dict[str, object]] = {
    **ADMIN_UNAUTHORIZED_RESPONSE,
    **ADMIN_NOT_FOUND_RESPONSE,
    403: {
        "model": ResponseResult[SourceAccessErrorData],
        "description": "Access to the annotation knowledge base was refused",
    },
    409: {
        "model": ResponseResult[SourceAccessErrorData],
        "description": "Annotation source changed during the operation",
    },
    503: {
        "model": ResponseResult[SourceAccessErrorData],
        "description": "The annotation source is temporarily unavailable",
    },
}
_UPLOAD_ERRORS: dict[int | str, dict[str, object]] = {
    **_READ_ERRORS,
    413: {
        "model": ResponseResult[EvaluationImportErrorData],
        "description": "The upload or sheet exceeds its processing budget",
    },
    422: {
        "model": ResponseResult[EvaluationImportErrorData],
        "description": "The import contains invalid fields",
    },
}


def import_error_response(request: Request, exc: EvaluationImportError) -> JSONResponse:
    issues = [
        ValidationIssue(
            loc=(
                ["body", "file", str(issue.row), issue.field]
                if issue.row is not None
                else ["body", issue.field]
            ),
            msg=issue.message,
            type="value_error",
        )
        for issue in exc.issues
    ]
    response = ResponseResult[EvaluationImportErrorData](
        code=CODE_VALIDATION_ERROR,
        msg=str(exc),
        trace_id=ensure_trace_id(request),
        data=EvaluationImportErrorData(errors=issues, valid_case_count=exc.valid_count),
    )
    return JSONResponse(response.model_dump(mode="json"), status_code=exc.status)


async def _parse_upload(request: Request, file: UploadFile) -> ParsedDataset:
    settings: Settings = request.app.state.settings
    try:
        raw = await read_upload_capped(file, max_bytes=settings.preview_max_bytes)
    except RequestValidationError:
        raise EvaluationImportError(
            [ImportIssue(None, "file", "评测文件大小超出上限")], status=413
        ) from None
    return await run_in_threadpool(
        parse_dataset, file.filename or "", raw, max_cases=settings.evaluation_max_cases
    )


def _datasets(request: Request) -> EvaluationDatasets:
    session: Session = request.state.db_session
    factory: sessionmaker[Session] = request.app.state.session_factory
    settings: Settings = request.app.state.settings
    return EvaluationDatasets(session, EvaluationAccess(factory, settings))


def _version(row: EvaluationDatasetVersion) -> EvaluationVersionData:
    return EvaluationVersionData(
        id=row.id,
        dataset_id=row.dataset_id,
        version_number=row.version_number,
        source_knowledge_base_id=row.source_knowledge_base_id,
        content_digest=row.content_digest,
        case_count=len(row.cases_json),
        created_at=row.created_at,
    )


def _dataset(
    row: EvaluationDataset, version: EvaluationDatasetVersion
) -> EvaluationDatasetData:
    return EvaluationDatasetData(
        id=row.id,
        name=row.name,
        created_at=row.created_at,
        latest_version=_version(version),
    )


def _page[T, U](
    items: Sequence[T], offset: int, limit: int, project: Callable[[T], U]
) -> EvaluationPage[U]:
    return EvaluationPage(
        items=[project(item) for item in items[offset : offset + limit]],
        total=len(items),
        offset=offset,
        limit=limit,
    )


def _result[T](request: Request, data: T) -> ResponseResult[T]:
    return ResponseResult(
        code=CODE_SUCCESS, msg="success", trace_id=ensure_trace_id(request), data=data
    )


def _preview_cases(cases: Sequence[BoundDatasetCase]) -> list[DatasetCasePreview]:
    return [DatasetCasePreview.model_validate(case.model_dump()) for case in cases]


def _create(
    service: EvaluationDatasets,
    name: str,
    admin_id: str,
    kb_id: str,
    parsed: ParsedDataset,
) -> EvaluationDatasetData:
    trimmed = name.strip()
    if not trimmed or "\x00" in trimmed:
        raise EvaluationImportError(
            [ImportIssue(None, "name", "请填写有效的评测集名称")]
        )
    data = _dataset(
        *service.create(trimmed, admin_id, kb_id, service.bind(kb_id, parsed))
    )
    service.session.commit()
    return data


def _new_version(
    service: EvaluationDatasets, dataset_id: str, kb_id: str, parsed: ParsedDataset
) -> EvaluationVersionData:
    row = service.add_version(dataset_id, kb_id, service.bind(kb_id, parsed))
    data = _version(row)
    service.session.commit()
    return data


def create_evaluation_router(
    require_admin: Callable[..., Generator[Admin, None, None]],
) -> APIRouter:
    router = APIRouter(prefix=DATASET_PATH, tags=["evaluation"])

    @router.get(
        "/template",
        summary="Get the synthetic evaluation dataset template",
        response_model=ResponseResult[DatasetTemplateData],
        responses=ADMIN_UNAUTHORIZED_RESPONSE,
    )
    def download_template(
        request: Request,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[DatasetTemplateData]:
        return _result(
            request,
            DatasetTemplateData(
                filename="evaluation-dataset.csv", content=template_csv().decode()
            ),
        )

    @router.post(
        "/validate",
        summary="Validate an evaluation dataset upload",
        response_model=ResponseResult[DatasetPreviewData],
        responses=_UPLOAD_ERRORS,
    )
    async def validate_dataset(
        request: Request,
        source_knowledge_base_id: Annotated[str, Form(min_length=1, max_length=128)],
        file: Annotated[UploadFile, File()],
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[DatasetPreviewData] | JSONResponse:
        try:
            parsed = await _parse_upload(request, file)
            cases = await run_in_threadpool(
                _datasets(request).bind, source_knowledge_base_id, parsed
            )
        except EvaluationImportError as exc:
            return import_error_response(request, exc)
        return _result(
            request,
            DatasetPreviewData(case_count=len(cases), cases=_preview_cases(cases)),
        )

    @router.get(
        "",
        summary="List readable evaluation datasets",
        response_model=ResponseResult[EvaluationPage[EvaluationDatasetData]],
        responses=_READ_ERRORS,
    )
    def list_datasets(
        request: Request,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        dataset_id: Annotated[str | None, Query(max_length=128)] = None,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[EvaluationPage[EvaluationDatasetData]]:
        items = _datasets(request).all_datasets(dataset_id)
        return _result(
            request, _page(items, offset, limit, lambda pair: _dataset(*pair))
        )

    @router.post(
        "",
        summary="Create a dataset and its first evaluation version",
        status_code=201,
        response_model=ResponseResult[EvaluationDatasetData],
        responses=_UPLOAD_ERRORS,
    )
    async def create_dataset(
        request: Request,
        name: Annotated[str, Form(min_length=1, max_length=128)],
        source_knowledge_base_id: Annotated[str, Form(min_length=1, max_length=128)],
        file: Annotated[UploadFile, File()],
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[EvaluationDatasetData] | JSONResponse:
        try:
            parsed = await _parse_upload(request, file)
            data = await run_in_threadpool(
                _create,
                _datasets(request),
                name,
                admin.id,
                source_knowledge_base_id,
                parsed,
            )
        except EvaluationImportError as exc:
            return import_error_response(request, exc)
        return _result(request, data)

    @router.get(
        "/{dataset_id}/versions",
        summary="List readable versions of an evaluation dataset",
        response_model=ResponseResult[EvaluationPage[EvaluationVersionData]],
        responses=_READ_ERRORS,
    )
    def list_versions(
        request: Request,
        dataset_id: str,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[EvaluationPage[EvaluationVersionData]]:
        items = _datasets(request).versions(dataset_id)
        return _result(request, _page(items, offset, limit, _version))

    @router.post(
        "/{dataset_id}/versions",
        summary="Import a new immutable evaluation dataset version",
        status_code=201,
        response_model=ResponseResult[EvaluationVersionData],
        responses=_UPLOAD_ERRORS,
    )
    async def create_version(
        request: Request,
        dataset_id: str,
        source_knowledge_base_id: Annotated[str, Form(min_length=1, max_length=128)],
        file: Annotated[UploadFile, File()],
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[EvaluationVersionData] | JSONResponse:
        try:
            parsed = await _parse_upload(request, file)
            data = await run_in_threadpool(
                _new_version,
                _datasets(request),
                dataset_id,
                source_knowledge_base_id,
                parsed,
            )
        except EvaluationImportError as exc:
            return import_error_response(request, exc)
        return _result(request, data)

    @router.get(
        "/{dataset_id}/versions/{version_id}/cases",
        summary="Read the authorized cases of an evaluation dataset version",
        response_model=ResponseResult[
            EvaluationPage[DatasetCasePreview | RestrictedCaseData]
        ],
        responses=_READ_ERRORS,
    )
    def list_cases(
        request: Request,
        dataset_id: str,
        version_id: str,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[EvaluationPage[DatasetCasePreview | RestrictedCaseData]]:
        service = _datasets(request)
        version = service.get_version(dataset_id, version_id)
        cases = [
            BoundDatasetCase.model_validate(row)
            for row in version.cases_json[offset : offset + limit]
        ]
        refs = [ref for case in cases for ref in case.access_refs()]
        readable = service.access.readable(
            service.session, version.source_knowledge_base_id, refs
        )
        data = EvaluationPage[DatasetCasePreview | RestrictedCaseData](
            total=len(version.cases_json),
            offset=offset,
            limit=limit,
            items=[
                DatasetCasePreview.model_validate(case.model_dump())
                if all(ref in readable for ref in case.access_refs())
                else RestrictedCaseData(case_id=case.case_id)
                for case in cases
            ],
        )
        return _result(request, data)

    return router
