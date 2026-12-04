"""Authenticated CRUD and replay for opt-in question conversations."""

from __future__ import annotations

from collections.abc import Callable, Generator
from datetime import UTC, datetime
from time import monotonic
from typing import Annotated, cast

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.api.admin import ADMIN_NOT_FOUND_RESPONSE, ADMIN_UNAUTHORIZED_RESPONSE
from rag_anchor.api.exceptions import (
    DocumentImportError,
    RateLimitExceededError,
    ResourceNotFoundError,
)
from rag_anchor.api.response import ResponseResult, ensure_trace_id
from rag_anchor.conversations import (
    EXECUTION_SECONDS,
    ConversationData,
    Conversations,
    NewConversation,
    NewScopedConversation,
    NewTurn,
    TurnData,
)
from rag_anchor.db.models import Admin, AskConversation, AskTurn
from rag_anchor.observability.rate_limit import FixedWindowRateLimiter

HISTORY_ACCESS_SECONDS = 20

Gateway = Annotated[str | None, Header(alias="X-RAG-Anchor-Cloud-Gateway")]


class ConversationPage(BaseModel):
    items: list[ConversationData]
    next_cursor: str | None
    enabled: bool


class RenameConversation(BaseModel):
    expected_version: int = Field(ge=1)
    title: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
    ]


class TurnPage(BaseModel):
    items: list[TurnData]
    has_more: bool


def _session(request: Request) -> Session:
    return cast(Session, request.state.db_session)


def _reply[T](request: Request, data: T) -> ResponseResult[T]:
    return ResponseResult(
        code=10000, msg="success", trace_id=ensure_trace_id(request), data=data
    )


def create_conversation_router(
    service: Conversations,
    require_admin: Callable[..., Generator[Admin, None, None]],
    limiter: FixedWindowRateLimiter,
) -> APIRouter:
    router = APIRouter(
        prefix="/api/v1/admin/ask-conversations", tags=["ask-conversations"]
    )
    errors = {
        **ADMIN_NOT_FOUND_RESPONSE,
        **ADMIN_UNAUTHORIZED_RESPONSE,
        409: {
            "model": ResponseResult[dict[str, str]],
            "description": "Conversation state conflict",
        },
    }

    @router.post(
        "",
        status_code=201,
        response_model=ResponseResult[ConversationData],
        responses=errors,
    )
    def create(
        body: NewConversation,
        request: Request,
        response: Response,
        gateway: Gateway = None,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ConversationData]:
        session = _session(request)
        data, created = service.create(session, admin.id, body, gateway or "")
        session.commit()
        response.status_code = 201 if created else 200
        return _reply(request, data)

    @router.post(
        "/scoped",
        status_code=201,
        response_model=ResponseResult[ConversationData],
        responses=errors,
        summary="Start a conversation restricted to selected published documents",
    )
    def create_scoped(
        body: NewScopedConversation,
        request: Request,
        response: Response,
        gateway: Gateway = None,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ConversationData]:
        session = _session(request)
        data, created = service.create(session, admin.id, body, gateway or "")
        session.commit()
        response.status_code = 201 if created else 200
        return _reply(request, data)

    @router.get("", response_model=ResponseResult[ConversationPage], responses=errors)
    def list_conversations(
        request: Request,
        gateway: Gateway = None,
        cursor: Annotated[str | None, Query(max_length=128)] = None,
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ConversationPage]:
        session = _session(request)
        clauses = [
            AskConversation.admin_id == admin.id,
            AskConversation.deleted_at.is_(None),
            AskConversation.expires_at > datetime.now(UTC),
        ]
        if cursor:
            clauses.append(AskConversation.id < cursor)
        rows = session.scalars(
            select(AskConversation)
            .where(*clauses)
            .order_by(AskConversation.id.desc())
            .limit(limit + 1)
        ).all()
        items: list[ConversationData] = []
        for row in rows[:limit]:
            try:
                service.available(row.knowledge_base_id, gateway or "")
                service.access.source(session, row.knowledge_base_id)
            except DocumentImportError as exc:
                if exc.status != 403:
                    raise
            else:
                items.append(ConversationData.model_validate(row, from_attributes=True))
        return _reply(
            request,
            ConversationPage(
                items=items,
                next_cursor=rows[limit - 1].id if len(rows) > limit else None,
                enabled=service.settings.ask_conversations_enabled,
            ),
        )

    @router.get(
        "/{conversation_id}",
        response_model=ResponseResult[ConversationData],
        responses=errors,
    )
    def get(
        conversation_id: str,
        request: Request,
        gateway: Gateway = None,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ConversationData]:
        row = service.get(_session(request), admin.id, conversation_id)
        service.available(row.knowledge_base_id, gateway or "")
        service.access.source(_session(request), row.knowledge_base_id)
        return _reply(
            request, ConversationData.model_validate(row, from_attributes=True)
        )

    @router.patch(
        "/{conversation_id}",
        response_model=ResponseResult[ConversationData],
        responses=errors,
    )
    def rename(
        conversation_id: str,
        body: RenameConversation,
        request: Request,
        gateway: Gateway = None,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[ConversationData]:
        session = _session(request)
        result = service.rename(
            session,
            admin.id,
            conversation_id,
            body.expected_version,
            body.title,
            gateway or "",
        )
        session.commit()
        return _reply(request, result)

    @router.delete(
        "/{conversation_id}", response_model=ResponseResult[None], responses=errors
    )
    def remove(
        conversation_id: str,
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[None]:
        session = _session(request)
        service.remove(session, admin.id, conversation_id)
        session.commit()
        return _reply(request, None)

    @router.get(
        "/{conversation_id}/turns",
        response_model=ResponseResult[TurnPage],
        responses=errors,
    )
    def list_turns(
        request: Request,
        conversation_id: str,
        gateway: Gateway = None,
        client_turn_id: Annotated[str | None, Query(max_length=128)] = None,
        after: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[TurnPage]:
        deadline = monotonic() + HISTORY_ACCESS_SECONDS
        session = _session(request)
        row = service.get(session, admin.id, conversation_id)
        service.available(row.knowledge_base_id, gateway or "")
        statement = select(AskTurn).where(AskTurn.conversation_id == row.id)
        if client_turn_id is not None:
            statement = statement.where(AskTurn.client_turn_id == client_turn_id)
        else:
            statement = statement.where(AskTurn.sequence > after)
        turns = session.scalars(
            statement.order_by(AskTurn.sequence).limit(limit + 1)
        ).all()
        return _reply(
            request,
            TurnPage(
                items=service.present(
                    session, row, turns[:limit], deadline=deadline, probe_workers=4
                ),
                has_more=len(turns) > limit,
            ),
        )

    @router.get(
        "/{conversation_id}/turns/{turn_id}",
        response_model=ResponseResult[TurnData],
        responses=errors,
    )
    def get_turn(
        request: Request,
        conversation_id: str,
        turn_id: str,
        gateway: Gateway = None,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[TurnData]:
        deadline = monotonic() + HISTORY_ACCESS_SECONDS
        session = _session(request)
        row = service.get(session, admin.id, conversation_id)
        service.available(row.knowledge_base_id, gateway or "")
        turn = session.get(AskTurn, turn_id)
        if turn is None or turn.conversation_id != row.id:
            raise ResourceNotFoundError("question turn not found")
        return _reply(
            request,
            service.present(session, row, [turn], deadline=deadline, probe_workers=4)[
                0
            ],
        )

    @router.post(
        "/{conversation_id}/turns",
        status_code=201,
        response_model=ResponseResult[TurnData],
        responses={
            **errors,
            429: {
                "model": ResponseResult[None],
                "description": "Query rate limit exceeded",
            },
        },
    )
    def submit(
        request: Request,
        response: Response,
        conversation_id: str,
        body: NewTurn,
        gateway: Gateway = None,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[TurnData]:
        session = _session(request)
        owner = admin.id
        deadline = monotonic() + EXECUTION_SECONDS
        client = request.client
        claim, turn_id = service.claim(
            session, owner, conversation_id, body, gateway or ""
        )
        if claim is not None and not limiter.allow(
            client.host if client else "unknown"
        ):
            session.rollback()
            raise RateLimitExceededError("query_rate_limited")
        session.commit()
        session.close()
        if claim is not None:
            deadline = min(
                deadline,
                monotonic()
                + (claim.execution_until - datetime.now(UTC)).total_seconds(),
            )
            service.execute(claim, gateway or "", deadline=deadline)
        with service.factory() as readback:
            row = service.get(readback, owner, conversation_id)
            service.available(row.knowledge_base_id, gateway or "")
            turn = readback.get_one(AskTurn, turn_id)
            data = service.present(readback, row, [turn], deadline=deadline)[0]
            response.status_code = (
                202 if data.status == "running" else 201 if claim else 200
            )
            return _reply(request, data)

    return router
