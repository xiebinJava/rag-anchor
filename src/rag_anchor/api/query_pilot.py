"""Administrator controls for approved single-library query trials."""

from __future__ import annotations

from collections.abc import Callable, Generator
from typing import cast

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from rag_anchor.api.admin import ADMIN_NOT_FOUND_RESPONSE, ADMIN_UNAUTHORIZED_RESPONSE
from rag_anchor.api.exceptions import ResourceNotFoundError
from rag_anchor.api.response import ResponseResult, ensure_trace_id
from rag_anchor.db.models import Admin, KnowledgeBase
from rag_anchor.rag.automatic_pilot import AutomaticPilot, PilotStatus


class PilotUpdate(BaseModel):
    enabled: bool
    expected_epoch: int = Field(ge=0)


def create_query_pilot_router(
    pilot: AutomaticPilot,
    require_admin: Callable[..., Generator[Admin, None, None]],
) -> APIRouter:
    router = APIRouter(
        prefix="/api/v1/admin/knowledge-bases/{knowledge_base_id}/query-pilot",
        tags=["query-pilot"],
    )
    errors = {
        **ADMIN_NOT_FOUND_RESPONSE,
        **ADMIN_UNAUTHORIZED_RESPONSE,
        409: {
            "model": ResponseResult[dict[str, str]],
            "description": "Gate or epoch conflict",
        },
    }

    @router.get("", response_model=ResponseResult[PilotStatus], responses=errors)
    def show(
        knowledge_base_id: str,
        request: Request,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[PilotStatus]:
        session = cast(Session, request.state.db_session)
        library = session.get(KnowledgeBase, knowledge_base_id)
        if library is None:
            raise ResourceNotFoundError("knowledge base not found")
        return ResponseResult(
            code=10000,
            msg="success",
            trace_id=ensure_trace_id(request),
            data=pilot.status(session, library),
        )

    @router.put("", response_model=ResponseResult[PilotStatus], responses=errors)
    def configure(
        knowledge_base_id: str,
        body: PilotUpdate,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[PilotStatus]:
        session = cast(Session, request.state.db_session)
        data = pilot.configure(
            session, knowledge_base_id, admin.id, body.enabled, body.expected_epoch
        )
        session.commit()
        return ResponseResult(
            code=10000,
            msg="success",
            trace_id=ensure_trace_id(request),
            data=data,
        )

    return router
