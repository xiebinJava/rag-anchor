"""Typed query request/response models and route construction."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Generator
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request, Response, Security
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from rag_anchor.api.errors import ValidationErrorData
from rag_anchor.api.exceptions import RateLimitExceededError
from rag_anchor.api.release_quality import (
    ANSWER_IDENTITY_HEADER,
    CORPUS_HEADER,
    INDEX_HEADER,
    MODEL_HEADER,
    PROOF_HEADER,
    ReleaseCorpusData,
    capture,
    describe,
    verify_result,
)
from rag_anchor.api.response import ResponseResult, ensure_trace_id
from rag_anchor.db.models import Admin
from rag_anchor.evaluation.datasets import EvaluationAccess
from rag_anchor.feedback_receipts import FeedbackReceipts
from rag_anchor.observability import metrics as obs_metrics
from rag_anchor.observability.rate_limit import FixedWindowRateLimiter
from rag_anchor.rag.automatic_pilot import AutomaticPilot
from rag_anchor.rag.document_scope import DocumentScope
from rag_anchor.rag.models import QueryResult
from rag_anchor.rag.query import QueryService

logger = logging.getLogger("rag_anchor.api.query")
cloud_gateway = APIKeyHeader(
    name="X-RAG-Anchor-Cloud-Gateway",
    scheme_name="CloudQueryGateway",
    description="Server-side gateway key for approved cloud knowledge bases.",
    auto_error=False,
)


class QueryRequest(BaseModel):
    """Input accepted by the query endpoint.

    HTTP ``top_k`` bounds stay default=3, ge=1, le=5. Internal retrieval may
    default to a different top_k; that must not change this public contract.
    """

    question: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=3, ge=1, le=5)
    knowledge_base_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Optional KB scope; defaults to the configured default KB",
    )

    @field_validator("question")
    @classmethod
    def question_must_contain_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("question must contain non-whitespace text")
        return value


class ScopedConsoleQueryRequest(QueryRequest):
    document_ids: DocumentScope


class Citation(BaseModel):
    """A source reference attached to grounded query output."""

    document_id: str
    title: str
    source_url: str
    chunk_id: str
    position: int
    snippet: str


class QueryData(BaseModel):
    """Public query result payload."""

    answer: str | None
    citations: list[Citation]
    no_answer: bool


class ConsoleQueryData(QueryData):
    feedback_receipt: str | None = None


_QUERY_ERRORS: dict[int | str, dict[str, object]] = {
    403: {
        "model": ResponseResult[dict[str, str]],
        "description": "The knowledge base requires the approved query gateway",
    },
    404: {
        "model": ResponseResult[None],
        "description": "Configured knowledge base not found",
    },
    409: {
        "model": ResponseResult[None],
        "description": "Index not ready",
    },
    422: {
        "model": ResponseResult[ValidationErrorData],
        "description": "Request validation error",
    },
    429: {
        "model": ResponseResult[None],
        "description": "Query rate limit exceeded",
    },
    500: {
        "model": ResponseResult[None],
        "description": "Citation validation error",
    },
    502: {
        "model": ResponseResult[None],
        "description": "Embedding or answer provider error",
    },
    503: {
        "model": ResponseResult[None],
        "description": "Database or index unavailable",
    },
}


def query_data(result: QueryResult) -> QueryData:
    # From Task 6 onward: citations are the validated cited set only
    # (citation_chunk_ids ∩ retrieval evidence), not the full evidence list.
    citation_items = result.cited_chunks
    return QueryData(
        answer=result.answer,
        citations=[
            Citation(
                document_id=item.chunk.document_id,
                title=item.chunk.title,
                source_url=item.chunk.source_url,
                chunk_id=item.chunk.chunk_id,
                position=item.chunk.position,
                snippet=item.chunk.text,
            )
            for item in citation_items
        ],
        no_answer=result.no_answer,
    )


def create_query_router(
    query_service: QueryService,
    trace_id_factory: Callable[[], str],
    *,
    rate_limiter: FixedWindowRateLimiter | None = None,
    authorize_query: Callable[[str, str], None] | None = None,
    feedback_receipts: FeedbackReceipts | None = None,
    automatic_pilot: AutomaticPilot | None = None,
    require_admin: Callable[..., Generator[Admin, None, None]] | None = None,
    release_access: EvaluationAccess | None = None,
) -> APIRouter:
    """Create the query router with an injected service seam."""

    router = APIRouter()
    limiter = rate_limiter

    def execute(
        request: QueryRequest,
        raw_request: Request,
        gateway_key: str | None,
        *,
        console_response: Response | None = None,
    ) -> tuple[str, QueryResult]:
        trace_id = trace_id_factory()
        raw_request.state.trace_id = trace_id
        if limiter is not None:
            client = raw_request.client
            key = client.host if client is not None else "unknown"
            if not limiter.allow(key):
                obs_metrics.incr("query_rate_limited")
                raise RateLimitExceededError("query_rate_limited")
        if authorize_query is not None:
            authorize_query(
                request.knowledge_base_id or query_service.default_knowledge_base_id,
                gateway_key or "",
            )
        started = time.perf_counter()
        if console_response is None:
            result = query_service.query(
                request.question,
                request.top_k,
                knowledge_base_id=request.knowledge_base_id,
            )
        elif isinstance(request, ScopedConsoleQueryRequest):
            result = query_service.query(
                request.question,
                request.top_k,
                knowledge_base_id=request.knowledge_base_id,
                document_ids=tuple(request.document_ids),
                subquery_pilot=True,
            )
        elif automatic_pilot is not None:
            result = automatic_pilot.run(
                query_service,
                request.question,
                request.top_k,
                request.knowledge_base_id,
            )
        else:
            result = query_service.query(
                request.question,
                request.top_k,
                knowledge_base_id=request.knowledge_base_id,
                subquery_pilot=True,
            )
        latency_ms = (time.perf_counter() - started) * 1000.0
        citation_count = len(result.cited_chunks)
        if console_response is not None:
            console_response.headers["X-RAG-Anchor-Retrieval-Queries"] = str(
                result.retrieval_query_count
            )
            timing = (
                ("rag-planning", result.planner_latency_ms),
                ("rag-retrieval", result.retrieval_latency_ms),
                ("rag-generation", result.generation_latency_ms),
                ("rag-query", latency_ms),
            )
            console_response.headers["Server-Timing"] = ", ".join(
                f"{name};dur={elapsed:.3f}"
                for name, elapsed in timing
                if elapsed is not None
            )
        logger.info(
            "query_completed",
            extra={
                "trace_id": trace_id,
                "latency_ms": round(latency_ms, 3),
                "retriever_version": result.retriever_version,
                "retrieval_query_count": result.retrieval_query_count,
                "retrieved_chunk_ids": [
                    item.chunk.chunk_id for item in result.evidence
                ],
                "retrieval_latency_ms": result.retrieval_latency_ms,
                "embedding_provider": result.embedding_provider,
                "embedding_model_key": result.embedding_model_key,
                "embedding_version": result.embedding_version,
                "answer_provider": result.answer_provider,
                "generator_version": result.generator_version,
                "generator_model_key": result.generator_model_key,
                "generation_latency_ms": result.generation_latency_ms,
                "citation_count": citation_count,
                "no_answer": result.no_answer,
                "top_k": request.top_k,
                "knowledge_base_id": (
                    request.knowledge_base_id or query_service.default_knowledge_base_id
                ),
            },
        )
        return trace_id, result

    @router.post(
        "/api/v1/query",
        response_model=ResponseResult[QueryData],
        tags=["query"],
        summary="Query the knowledge base",
        description="Cloud document knowledge bases require the configured gateway.",
        openapi_extra={"security": [{}]},
        responses=_QUERY_ERRORS,
    )
    def query(
        request: QueryRequest,
        raw_request: Request,
        gateway_key: Annotated[str | None, Security(cloud_gateway)],
    ) -> ResponseResult[QueryData]:
        trace_id, result = execute(request, raw_request, gateway_key)
        return ResponseResult(
            code=10000, msg="success", trace_id=trace_id, data=query_data(result)
        )

    def console_response(
        request: QueryRequest,
        raw_request: Request,
        response: Response,
        admin: Admin,
        gateway_key: str | None,
        release_proof: bool = False,
    ) -> ResponseResult[ConsoleQueryData]:
        admin_id = admin.id
        # Release the auth session before waiting for remote models.
        session: Session = raw_request.state.db_session
        session.close()
        raw_request.state.db_session = None
        library = request.knowledge_base_id or query_service.default_knowledge_base_id
        access = release_access if release_proof else None
        if access is not None and authorize_query is not None:
            authorize_query(library, gateway_key or "")
        before = (
            describe(access, capture(access, library)) if access is not None else None
        )
        trace_id, result = execute(
            request, raw_request, gateway_key, console_response=response
        )
        if access is not None and before is not None:
            corpus = capture(access, library)
            proof = describe(access, corpus)
            verify_result(before, proof, corpus, result)
            response.headers[INDEX_HEADER] = proof.index_id
            response.headers[CORPUS_HEADER] = proof.corpus_digest
            response.headers[MODEL_HEADER] = proof.model_config_digest
            if result.answer_model_evidence is not None:
                response.headers[ANSWER_IDENTITY_HEADER] = (
                    result.answer_model_evidence.fingerprint
                )

        data = ConsoleQueryData.model_validate(query_data(result).model_dump())
        if feedback_receipts is not None:
            data.feedback_receipt = feedback_receipts.issue(
                admin_id=admin_id,
                trace_id=trace_id,
                knowledge_base_id=(
                    request.knowledge_base_id or query_service.default_knowledge_base_id
                ),
                question=request.question,
                result=result,
                document_ids=(
                    request.document_ids
                    if isinstance(request, ScopedConsoleQueryRequest)
                    else None
                ),
            )
            if data.feedback_receipt is not None:
                response.headers["Cache-Control"] = "no-store"
        return ResponseResult(code=10000, msg="success", trace_id=trace_id, data=data)

    if require_admin is not None:
        admin_errors = {
            **_QUERY_ERRORS,
            401: {
                "model": ResponseResult[None],
                "description": "Admin bearer token required",
            },
        }

        if release_access is not None:
            access = release_access

            @router.get(
                "/api/v1/admin/query/release-corpus/{library_id}",
                response_model=ResponseResult[ReleaseCorpusData],
                tags=["query"],
                summary="Read the release corpus and model fingerprints",
                responses=admin_errors,
            )
            def release_corpus(
                library_id: str,
                request: Request,
                response: Response,
                admin: Admin = Depends(require_admin),  # noqa: B008
                gateway_key: Annotated[
                    str | None, Header(alias="X-RAG-Anchor-Cloud-Gateway")
                ] = None,
            ) -> ResponseResult[ReleaseCorpusData]:
                del admin
                if authorize_query is not None:
                    authorize_query(library_id, gateway_key or "")
                response.headers["Cache-Control"] = "no-store"
                return ResponseResult(
                    code=10000,
                    msg="success",
                    trace_id=ensure_trace_id(request),
                    data=describe(access, capture(access, library_id)),
                )

        @router.post(
            "/api/v1/admin/query",
            response_model=ResponseResult[ConsoleQueryData],
            tags=["query"],
            summary="Query a knowledge base from the console",
            description=(
                "Requires an admin session. Eligible explicit double questions may "
                "use the configured pilot allowlist. Cloud document access retains "
                "the configured gateway requirement."
            ),
            responses=admin_errors,
        )
        def console_query(
            request: QueryRequest,
            raw_request: Request,
            response: Response,
            admin: Admin = Depends(require_admin),  # noqa: B008
            gateway_key: Annotated[
                str | None, Header(alias="X-RAG-Anchor-Cloud-Gateway")
            ] = None,
            release_proof: Annotated[bool, Header(alias=PROOF_HEADER)] = False,
        ) -> ResponseResult[ConsoleQueryData]:
            return console_response(
                request, raw_request, response, admin, gateway_key, release_proof
            )

        @router.post(
            "/api/v1/admin/query/scoped",
            response_model=ResponseResult[ConsoleQueryData],
            tags=["query"],
            summary="Query selected documents within one knowledge base",
            description=(
                "Requires an admin session. Retrieval is limited to the requested "
                "published documents. Cloud access retains the gateway requirement."
            ),
            responses={
                **admin_errors,
                409: {
                    "model": ResponseResult[dict[str, str] | None],
                    "description": "Index not ready or selected documents unavailable",
                },
            },
        )
        def scoped_console_query(
            request: ScopedConsoleQueryRequest,
            raw_request: Request,
            response: Response,
            admin: Admin = Depends(require_admin),  # noqa: B008
            gateway_key: Annotated[
                str | None, Header(alias="X-RAG-Anchor-Cloud-Gateway")
            ] = None,
            release_proof: Annotated[bool, Header(alias=PROOF_HEADER)] = False,
        ) -> ResponseResult[ConsoleQueryData]:
            return console_response(
                request, raw_request, response, admin, gateway_key, release_proof
            )

    return router
