"""Admin bootstrap, login, and token lifecycle."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from rag_anchor.api.exceptions import ConflictError, UnauthorizedError
from rag_anchor.auth.passwords import hash_password, verify_password
from rag_anchor.auth.tokens import expiry_utc, generate_token, hash_token
from rag_anchor.db.models import Admin, AdminToken

logger = logging.getLogger("rag_anchor.auth")

# Transaction-scoped advisory lock key for first-admin bootstrap.
_ADMIN_BOOTSTRAP_LOCK_KEY = 0x52414741_0001


@dataclass(frozen=True, slots=True)
class IssuedToken:
    token: str
    expires_at: datetime
    admin_id: str
    username: str


class AuthService:
    """Persistence-backed auth operations for the control plane."""

    def __init__(self, session: Session, *, token_ttl_hours: float = 12.0) -> None:
        self._session = session
        self._token_ttl_hours = token_ttl_hours

    def admin_count(self) -> int:
        return int(self._session.scalar(select(func.count()).select_from(Admin)) or 0)

    def bootstrap(
        self, username: str, password: str, *, trace_id: str | None = None
    ) -> IssuedToken:
        started = time.perf_counter()
        # Serialize concurrent bootstrap attempts across sessions.
        self._session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": _ADMIN_BOOTSTRAP_LOCK_KEY},
        )
        if self.admin_count() > 0:
            raise ConflictError("admin already initialized")
        cleaned = username.strip()
        if not cleaned:
            raise ValueError("username must not be empty")
        admin = Admin(
            id=str(uuid4()),
            username=cleaned,
            password_hash=hash_password(password),
        )
        self._session.add(admin)
        self._session.flush()
        issued = self._issue_token(admin)
        extra: dict[str, object] = {
            "admin_id": admin.id,
            "username": admin.username,
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
        }
        if trace_id:
            extra["trace_id"] = trace_id
        logger.info("admin_bootstrapped", extra=extra)
        return issued

    def login(
        self, username: str, password: str, *, trace_id: str | None = None
    ) -> IssuedToken:
        started = time.perf_counter()
        admin = self._session.scalar(
            select(Admin).where(Admin.username == username.strip())
        )
        # Uniform failure path — do not reveal whether the user exists.
        if admin is None or not verify_password(password, admin.password_hash):
            raise UnauthorizedError("invalid credentials")
        issued = self._issue_token(admin)
        extra: dict[str, object] = {
            "admin_id": admin.id,
            "username": admin.username,
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
        }
        if trace_id:
            extra["trace_id"] = trace_id
        logger.info("admin_login", extra=extra)
        return issued

    def revoke_token(self, raw_token: str, *, trace_id: str | None = None) -> None:
        started = time.perf_counter()
        record = self._lookup_token(raw_token, allow_expired=True)
        if record is None:
            raise UnauthorizedError("authentication required")
        if record.revoked_at is None:
            record.revoked_at = datetime.now(UTC)
            self._session.flush()
        extra: dict[str, object] = {
            "admin_id": record.admin_id,
            "token_id": record.id,
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
        }
        if trace_id:
            extra["trace_id"] = trace_id
        logger.info("admin_logout", extra=extra)

    def require_admin(self, raw_token: str | None) -> Admin:
        if not raw_token:
            raise UnauthorizedError("authentication required")
        record = self._lookup_token(raw_token, allow_expired=False)
        if record is None:
            raise UnauthorizedError("authentication required")
        admin = self._session.get(Admin, record.admin_id)
        if admin is None:
            raise UnauthorizedError("authentication required")
        return admin

    def _issue_token(self, admin: Admin) -> IssuedToken:
        raw = generate_token()
        expires_at = expiry_utc(hours=self._token_ttl_hours)
        row = AdminToken(
            id=str(uuid4()),
            admin_id=admin.id,
            token_hash=hash_token(raw),
            expires_at=expires_at,
        )
        self._session.add(row)
        self._session.flush()
        return IssuedToken(
            token=raw,
            expires_at=expires_at,
            admin_id=admin.id,
            username=admin.username,
        )

    def _lookup_token(
        self, raw_token: str, *, allow_expired: bool
    ) -> AdminToken | None:
        digest = hash_token(raw_token)
        row = self._session.scalar(
            select(AdminToken).where(AdminToken.token_hash == digest)
        )
        if row is None:
            return None
        if row.revoked_at is not None:
            return None
        expires = row.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if not allow_expired and expires <= datetime.now(UTC):
            return None
        return row
