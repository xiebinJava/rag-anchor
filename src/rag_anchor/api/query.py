"""Typed query request/response models and route construction."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, field_validator

from rag_anchor.api.errors import ValidationErrorData
from rag_anchor.api.exceptions import RateLimitExceededError
from rag_anchor.api.response import ResponseResult
from rag_anchor.observability import metrics as obs_metrics
from rag_anchor.observability.rate_limit import FixedWindowRateLimiter
from rag_anchor.rag.models import QueryResult
from rag_anchor.rag.query import QueryService

logger = logging.getLogger("rag_anchor.api.query")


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


def _query_data(result: QueryResult) -> QueryData:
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
) -> APIRouter:
    """Create the query router with an injected service seam."""

    router = APIRouter()
    limiter = rate_limiter

    @router.post(
        "/api/v1/query",
        response_model=ResponseResult[QueryData],
        tags=["query"],
        summary="Query the knowledge base",
        openapi_extra={"security": []},
        responses={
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
        },
    )
    def query(
        request: QueryRequest,
        raw_request: Request,
    ) -> ResponseResult[QueryData]:
        trace_id = trace_id_factory()
        raw_request.state.trace_id = trace_id
        if limiter is not None:
            client = raw_request.client
            key = client.host if client is not None else "unknown"
            if not limiter.allow(key):
                obs_metrics.incr("query_rate_limited")
                raise RateLimitExceededError("query_rate_limited")
        started = time.perf_counter()
        result = query_service.query(
            request.question,
            request.top_k,
            knowledge_base_id=request.knowledge_base_id,
        )
        latency_ms = (time.perf_counter() - started) * 1000.0
        citation_count = len(result.cited_chunks)
        logger.info(
            "query_completed",
            extra={
                "trace_id": trace_id,
                "latency_ms": round(latency_ms, 3),
                "retriever_version": result.retriever_version,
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
        return ResponseResult(
            code=10000,
            msg="success",
            trace_id=trace_id,
            data=_query_data(result),
        )

    return router
