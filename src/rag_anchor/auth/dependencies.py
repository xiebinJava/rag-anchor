"""FastAPI dependencies for admin bearer auth."""

from __future__ import annotations

from collections.abc import Callable, Generator
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.auth.service import AuthService
from rag_anchor.db.models import Admin

_bearer = HTTPBearer(scheme_name="Bearer", auto_error=False)


def build_require_admin(
    session_factory: sessionmaker[Session],
    *,
    token_ttl_hours: float,
) -> Callable[..., Generator[Admin, None, None]]:
    """Create a FastAPI dependency that resolves the current admin.

    Uses a yield/finally pattern so the DB session is always closed — including
    when FastAPI rejects the request with 422 before the route body runs.
    Handlers that commit/rollback and close should set ``request.state.db_session``
    to ``None`` so this cleanup becomes a no-op.
    """

    def require_admin(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    ) -> Generator[Admin, None, None]:
        session: Session = session_factory()
        request.state.db_session = session
        try:
            service = AuthService(session, token_ttl_hours=token_ttl_hours)
            token = credentials.credentials if credentials is not None else None
            admin = service.require_admin(token)
            request.state.admin_id = admin.id
            request.state.admin_token = token
            yield admin
        finally:
            current = getattr(request.state, "db_session", None)
            if current is session:
                try:
                    session.rollback()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    session.close()
                finally:
                    request.state.db_session = None

    return require_admin
