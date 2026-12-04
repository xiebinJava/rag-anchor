"""Typed error responses for the public HTTP API."""

from __future__ import annotations

import logging
import re
from typing import Any, cast
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from rag_anchor.api.exceptions import (
    ConflictError,
    DatabaseUnavailableError,
    DocumentImportError,
    IndexNotReadyError,
    IndexUnavailableError,
    RateLimitExceededError,
    ResourceNotFoundError,
    UnauthorizedError,
)
from rag_anchor.api.response import ResponseResult
from rag_anchor.api.response import ValidationIssue as ValidationIssue
from rag_anchor.embeddings.indexing import IndexingError
from rag_anchor.embeddings.provider import EmbeddingProviderError
from rag_anchor.generation.citations import CitationValidationError
from rag_anchor.generation.provider import AnswerProviderError

logger = logging.getLogger("rag_anchor.api.errors")

# Stable M1 business codes (see design Global Constraints / §9.2).
CODE_SUCCESS = 10000
CODE_VALIDATION_ERROR = 40001
CODE_UNAUTHORIZED = 40101
CODE_SOURCE_ACCESS_DENIED = 40301
CODE_CONFLICT = 40902
CODE_RESOURCE_NOT_FOUND = 40401
CODE_INDEX_NOT_READY = 40901
CODE_CITATION_VALIDATION_ERROR = 50001
CODE_EMBEDDING_PROVIDER_ERROR = 50201
CODE_ANSWER_PROVIDER_ERROR = 50202
CODE_DATABASE_UNAVAILABLE = 50301
CODE_INDEX_UNAVAILABLE = 50302
CODE_DOCUMENT_IMPORT_UNAVAILABLE = 50303
CODE_RATE_LIMITED = 42901

_ANSWER_ERROR_STAGES = {
    "answer_timeout": "transport",
    "answer_connection_error": "transport",
    "answer_auth_error": "transport",
    "answer_rate_limited": "transport",
    "answer_upstream_5xx": "transport",
    "answer_client_error": "transport",
    "answer_http_error": "transport",
    "answer_malformed_json": "provider_response",
    "response_incomplete": "provider_response",
    "provider_refusal": "provider_response",
    "invalid_response": "provider_response",
    "invalid_answer": "validation",
    "invalid_citation": "validation",
}

_SENSITIVE_PATTERN = re.compile(
    r"(postgresql(\+\w+)?://\S+)"
    r"|(postgres://\S+)"
    r"|(password\s*[=:]\s*\S+)"
    r"|(pwd\s*[=:]\s*\S+)"
    r"|(\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b)",
    re.IGNORECASE,
)


class ValidationErrorData(BaseModel):
    """The data payload for a request validation response."""

    errors: list[ValidationIssue]


def _trace_id(request: Request | None) -> str:
    if request is not None:
        existing = getattr(request.state, "trace_id", None)
        if isinstance(existing, str) and existing:
            return existing
    return uuid4().hex


def _envelope(
    *,
    code: int,
    msg: str,
    data: Any = None,
    trace_id: str | None = None,
) -> dict[str, Any]:
    return ResponseResult[Any](
        code=code,
        msg=msg,
        trace_id=trace_id or uuid4().hex,
        data=data,
    ).model_dump(mode="json")


def redacted_exception_summary(exception: BaseException, *, limit: int = 160) -> str:
    """Return a log-safe summary without SQL, URLs, or connection params."""

    name = type(exception).__name__
    # SQLAlchemy (and similar driver) messages often embed SQL/params/DSN.
    if isinstance(exception, SQLAlchemyError):
        return name
    module = type(exception).__module__ or ""
    if module.startswith("sqlalchemy") or module.startswith("psycopg"):
        return name

    # Provider and indexing failures can carry arbitrary upstream or source
    # text. Keep only the stable type; never persist the exception payload.
    if isinstance(
        exception, (EmbeddingProviderError, AnswerProviderError, IndexingError)
    ):
        return name

    # Controlled domain errors use short, non-sensitive messages.
    if isinstance(
        exception,
        (
            DatabaseUnavailableError,
            IndexNotReadyError,
            IndexUnavailableError,
            ResourceNotFoundError,
            CitationValidationError,
        ),
    ):
        raw = str(exception).strip()
        if not raw:
            return name
        cleaned = _SENSITIVE_PATTERN.sub("<redacted>", raw)
        if len(cleaned) > limit:
            cleaned = f"{cleaned[: limit - 3]}..."
        return f"{name}: {cleaned}"

    # Unknown exceptions: type only — never trust str(exception).
    return name


def _log_error(
    request: Request,
    *,
    error_type: str,
    exception: BaseException,
    code: int,
) -> None:
    trace_id = _trace_id(request)
    # Avoid logger.exception: its default formatting includes str(exception).
    logger.error(
        "request_error",
        extra={
            "trace_id": trace_id,
            "error_type": error_type,
            "error_code": code,
            "path": str(request.url.path),
            "exception_type": type(exception).__name__,
            "exception_summary": redacted_exception_summary(exception),
        },
    )


async def request_validation_exception_handler(
    request: Request, exception: Exception
) -> JSONResponse:
    validation_error = cast(RequestValidationError, exception)
    raw_errors = cast(list[dict[str, Any]], validation_error.errors())
    issues = [
        ValidationIssue(
            loc=[str(part) for part in error["loc"]],
            msg=str(error["msg"]),
            type=str(error["type"]),
        )
        for error in raw_errors
    ]
    trace_id = _trace_id(request)
    logger.info(
        "validation_error",
        extra={
            "trace_id": trace_id,
            "error_type": "validation_error",
            "error_code": CODE_VALIDATION_ERROR,
            "issue_count": len(issues),
        },
    )
    envelope = ResponseResult[ValidationErrorData](
        code=CODE_VALIDATION_ERROR,
        msg="validation_error",
        trace_id=trace_id,
        data=ValidationErrorData(errors=issues),
    )
    return JSONResponse(status_code=422, content=envelope.model_dump(mode="json"))


async def citation_validation_exception_handler(
    request: Request, exception: Exception
) -> JSONResponse:
    _log_error(
        request,
        error_type="citation_validation_error",
        exception=exception,
        code=CODE_CITATION_VALIDATION_ERROR,
    )
    return JSONResponse(
        status_code=500,
        content=_envelope(
            code=CODE_CITATION_VALIDATION_ERROR,
            msg="citation_validation_error",
            trace_id=_trace_id(request),
        ),
    )


async def answer_provider_exception_handler(
    request: Request, exception: Exception
) -> JSONResponse:
    failure = cast(AnswerProviderError, exception)
    reason = (
        failure.reason
        if failure.reason in _ANSWER_ERROR_STAGES
        else "generation_failed"
    )
    stage = _ANSWER_ERROR_STAGES.get(reason, "generation")
    trace_id = _trace_id(request)
    logger.error(
        "request_error trace_id=%s error_type=answer_provider_error stage=%s reason=%s",
        trace_id,
        stage,
        reason,
        extra={
            "trace_id": trace_id,
            "error_type": "answer_provider_error",
            "error_code": CODE_ANSWER_PROVIDER_ERROR,
            "path": request.url.path,
            "exception_type": type(failure).__name__,
            "exception_summary": redacted_exception_summary(failure),
            "answer_error_stage": stage,
            "answer_error_reason": reason,
        },
    )
    return JSONResponse(
        status_code=502,
        content=_envelope(
            code=CODE_ANSWER_PROVIDER_ERROR,
            msg="answer_provider_error",
            trace_id=trace_id,
        ),
    )


async def embedding_provider_exception_handler(
    request: Request, exception: Exception
) -> JSONResponse:
    _log_error(
        request,
        error_type="embedding_provider_error",
        exception=exception,
        code=CODE_EMBEDDING_PROVIDER_ERROR,
    )
    return JSONResponse(
        status_code=502,
        content=_envelope(
            code=CODE_EMBEDDING_PROVIDER_ERROR,
            msg="embedding_provider_error",
            trace_id=_trace_id(request),
        ),
    )


async def database_unavailable_exception_handler(
    request: Request, exception: Exception
) -> JSONResponse:
    _log_error(
        request,
        error_type="database_unavailable",
        exception=exception,
        code=CODE_DATABASE_UNAVAILABLE,
    )
    return JSONResponse(
        status_code=503,
        content=_envelope(
            code=CODE_DATABASE_UNAVAILABLE,
            msg="database_unavailable",
            trace_id=_trace_id(request),
        ),
    )


async def sqlalchemy_exception_handler(
    request: Request, exception: Exception
) -> JSONResponse:
    """Map unexpected SQLAlchemy errors to the stable database envelope."""

    _log_error(
        request,
        error_type="database_unavailable",
        exception=exception,
        code=CODE_DATABASE_UNAVAILABLE,
    )
    return JSONResponse(
        status_code=503,
        content=_envelope(
            code=CODE_DATABASE_UNAVAILABLE,
            msg="database_unavailable",
            trace_id=_trace_id(request),
        ),
    )


async def index_not_ready_exception_handler(
    request: Request, exception: Exception
) -> JSONResponse:
    _log_error(
        request,
        error_type="index_not_ready",
        exception=exception,
        code=CODE_INDEX_NOT_READY,
    )
    return JSONResponse(
        status_code=409,
        content=_envelope(
            code=CODE_INDEX_NOT_READY,
            msg="index_not_ready",
            trace_id=_trace_id(request),
        ),
    )


async def index_unavailable_exception_handler(
    request: Request, exception: Exception
) -> JSONResponse:
    _log_error(
        request,
        error_type="index_unavailable",
        exception=exception,
        code=CODE_INDEX_UNAVAILABLE,
    )
    return JSONResponse(
        status_code=503,
        content=_envelope(
            code=CODE_INDEX_UNAVAILABLE,
            msg="index_unavailable",
            trace_id=_trace_id(request),
        ),
    )


async def resource_not_found_exception_handler(
    request: Request, exception: Exception
) -> JSONResponse:
    _log_error(
        request,
        error_type="resource_not_found",
        exception=exception,
        code=CODE_RESOURCE_NOT_FOUND,
    )
    return JSONResponse(
        status_code=404,
        content=_envelope(
            code=CODE_RESOURCE_NOT_FOUND,
            msg="resource_not_found",
            trace_id=_trace_id(request),
        ),
    )


async def unauthorized_exception_handler(
    request: Request, exception: Exception
) -> JSONResponse:
    del exception
    return JSONResponse(
        status_code=401,
        content=_envelope(
            code=CODE_UNAUTHORIZED,
            msg="authentication required",
            trace_id=_trace_id(request),
        ),
    )


async def conflict_exception_handler(
    request: Request, exception: Exception
) -> JSONResponse:
    message = str(exception).strip() or "conflict"
    return JSONResponse(
        status_code=409,
        content=_envelope(
            code=CODE_CONFLICT,
            msg=message,
            trace_id=_trace_id(request),
        ),
    )


async def rate_limit_exceeded_exception_handler(
    request: Request, exception: Exception
) -> JSONResponse:
    del exception
    _log_error(
        request,
        error_type="rate_limited",
        exception=RateLimitExceededError("query_rate_limited"),
        code=CODE_RATE_LIMITED,
    )
    return JSONResponse(
        status_code=429,
        content=_envelope(
            code=CODE_RATE_LIMITED,
            msg="query_rate_limited",
            data=None,
            trace_id=_trace_id(request),
        ),
    )


async def document_import_exception_handler(
    request: Request, exception: Exception
) -> JSONResponse:
    error = cast(DocumentImportError, exception)
    code = {
        403: CODE_SOURCE_ACCESS_DENIED,
        409: CODE_CONFLICT,
        413: CODE_VALIDATION_ERROR,
        503: CODE_DOCUMENT_IMPORT_UNAVAILABLE,
    }[error.status]
    data: dict[str, object] = {"reason": error.reason}
    if error.issues:
        data["errors"] = [issue.model_dump(mode="json") for issue in error.issues]
    return JSONResponse(
        status_code=error.status,
        content=_envelope(
            code=code,
            msg=error.reason,
            data=data,
            trace_id=_trace_id(request),
        ),
    )


def register_error_handlers(application: FastAPI) -> None:
    """Register stable error responses on an application instance."""

    application.add_exception_handler(
        RequestValidationError,
        request_validation_exception_handler,
    )
    application.add_exception_handler(
        CitationValidationError,
        citation_validation_exception_handler,
    )
    application.add_exception_handler(
        AnswerProviderError,
        answer_provider_exception_handler,
    )
    application.add_exception_handler(
        EmbeddingProviderError,
        embedding_provider_exception_handler,
    )
    application.add_exception_handler(
        DatabaseUnavailableError,
        database_unavailable_exception_handler,
    )
    application.add_exception_handler(
        SQLAlchemyError,
        sqlalchemy_exception_handler,
    )
    application.add_exception_handler(
        IndexNotReadyError,
        index_not_ready_exception_handler,
    )
    application.add_exception_handler(
        IndexUnavailableError,
        index_unavailable_exception_handler,
    )
    application.add_exception_handler(
        ResourceNotFoundError,
        resource_not_found_exception_handler,
    )
    application.add_exception_handler(
        UnauthorizedError,
        unauthorized_exception_handler,
    )
    application.add_exception_handler(
        DocumentImportError, document_import_exception_handler
    )
    application.add_exception_handler(
        ConflictError,
        conflict_exception_handler,
    )
    application.add_exception_handler(
        RateLimitExceededError,
        rate_limit_exceeded_exception_handler,
    )
