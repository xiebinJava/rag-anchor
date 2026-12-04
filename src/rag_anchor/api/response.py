"""Stable response models for the public HTTP API."""

from typing import TypeVar
from uuid import uuid4

from pydantic import BaseModel
from starlette.requests import Request

ResponseDataT = TypeVar("ResponseDataT")


class ValidationIssue(BaseModel):
    """One request validation problem."""

    loc: list[str]
    msg: str
    type: str


class ResponseResult[ResponseDataT](BaseModel):
    """The response envelope shared by public API routes."""

    code: int
    msg: str
    trace_id: str
    data: ResponseDataT | None = None


def ensure_trace_id(request: Request) -> str:
    """Bind or reuse request.state.trace_id so audit logs match the response."""

    existing = getattr(request.state, "trace_id", None)
    if isinstance(existing, str) and existing:
        return existing
    trace_id = uuid4().hex
    request.state.trace_id = trace_id
    return trace_id
