"""Auth HTTP routes for admin bootstrap, login, and logout."""

from __future__ import annotations

from collections.abc import Callable, Generator
from datetime import datetime
from uuid import uuid4

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.api.errors import ValidationErrorData
from rag_anchor.api.exceptions import UnauthorizedError
from rag_anchor.api.response import ResponseResult
from rag_anchor.auth.service import AuthService
from rag_anchor.db.models import Admin


class BootstrapRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)


class TokenData(BaseModel):
    token: str
    expires_at: datetime
    username: str


def _ensure_trace_id(request: Request) -> str:
    existing = getattr(request.state, "trace_id", None)
    if isinstance(existing, str) and existing:
        return existing
    trace_id = uuid4().hex
    request.state.trace_id = trace_id
    return trace_id


AUTH_UNAUTHORIZED_RESPONSE: dict[int | str, dict[str, object]] = {
    401: {
        "model": ResponseResult[None],
        "description": "Admin authentication required or invalid credentials",
    },
}
AUTH_CONFLICT_RESPONSE: dict[int | str, dict[str, object]] = {
    409: {
        "model": ResponseResult[None],
        "description": "Admin already initialized",
    },
}
AUTH_VALIDATION_RESPONSE: dict[int | str, dict[str, object]] = {
    422: {
        "model": ResponseResult[ValidationErrorData],
        "description": "Request validation error",
    },
}


def create_auth_router(
    session_factory: sessionmaker[Session],
    *,
    token_ttl_hours: float,
    require_admin: Callable[..., Generator[Admin, None, None]],
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

    def _service(request: Request) -> AuthService:
        session: Session = session_factory()
        request.state.db_session = session
        return AuthService(session, token_ttl_hours=token_ttl_hours)

    def _commit(request: Request) -> None:
        session: Session | None = getattr(request.state, "db_session", None)
        if session is None:
            return
        try:
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
            request.state.db_session = None

    @router.post(
        "/bootstrap",
        response_model=ResponseResult[TokenData],
        summary="Initialize the first local admin",
        openapi_extra={"security": []},
        responses=AUTH_CONFLICT_RESPONSE | AUTH_VALIDATION_RESPONSE,
    )
    def bootstrap(
        body: BootstrapRequest, request: Request
    ) -> ResponseResult[TokenData]:
        service = _service(request)
        trace_id = _ensure_trace_id(request)
        try:
            issued = service.bootstrap(body.username, body.password, trace_id=trace_id)
            _commit(request)
        except ValueError as exc:
            session = getattr(request.state, "db_session", None)
            if session is not None:
                session.rollback()
                session.close()
            from fastapi.exceptions import RequestValidationError

            raise RequestValidationError(
                [{"loc": ["body", "password"], "msg": str(exc), "type": "value_error"}]
            ) from exc
        except Exception:
            session = getattr(request.state, "db_session", None)
            if session is not None:
                session.rollback()
                session.close()
            raise
        return ResponseResult(
            code=10000,
            msg="success",
            trace_id=trace_id,
            data=TokenData(
                token=issued.token,
                expires_at=issued.expires_at,
                username=issued.username,
            ),
        )

    @router.post(
        "/login",
        response_model=ResponseResult[TokenData],
        summary="Exchange admin credentials for a bearer token",
        openapi_extra={"security": []},
        responses=AUTH_UNAUTHORIZED_RESPONSE | AUTH_VALIDATION_RESPONSE,
    )
    def login(body: LoginRequest, request: Request) -> ResponseResult[TokenData]:
        service = _service(request)
        trace_id = _ensure_trace_id(request)
        try:
            issued = service.login(body.username, body.password, trace_id=trace_id)
            _commit(request)
        except Exception:
            session = getattr(request.state, "db_session", None)
            if session is not None:
                session.rollback()
                session.close()
            raise
        return ResponseResult(
            code=10000,
            msg="success",
            trace_id=trace_id,
            data=TokenData(
                token=issued.token,
                expires_at=issued.expires_at,
                username=issued.username,
            ),
        )

    @router.post(
        "/logout",
        response_model=ResponseResult[None],
        summary="Revoke the current admin bearer token",
        responses=AUTH_UNAUTHORIZED_RESPONSE,
    )
    def logout(
        request: Request,
        _admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[None]:
        del _admin
        raw_token = getattr(request.state, "admin_token", None)
        if not raw_token:
            raise UnauthorizedError("authentication required")
        # require_admin already opened a session on request.state
        session: Session = request.state.db_session
        service = AuthService(session, token_ttl_hours=token_ttl_hours)
        trace_id = _ensure_trace_id(request)
        try:
            service.revoke_token(raw_token, trace_id=trace_id)
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
            request.state.db_session = None
        return ResponseResult(
            code=10000,
            msg="success",
            trace_id=trace_id,
            data=None,
        )

    @router.get(
        "/me",
        response_model=ResponseResult[dict[str, str]],
        summary="Return the authenticated admin profile",
        responses=AUTH_UNAUTHORIZED_RESPONSE,
    )
    def me(
        request: Request,
        admin: Admin = Depends(require_admin),  # noqa: B008
    ) -> ResponseResult[dict[str, str]]:
        session: Session | None = getattr(request.state, "db_session", None)
        if session is not None:
            session.close()
            request.state.db_session = None
        return ResponseResult(
            code=10000,
            msg="success",
            trace_id=_ensure_trace_id(request),
            data={"admin_id": admin.id, "username": admin.username},
        )

    return router
