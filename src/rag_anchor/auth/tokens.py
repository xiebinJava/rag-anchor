"""Opaque admin bearer token helpers."""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta


def generate_token() -> str:
    """Return a high-entropy opaque bearer token (plaintext, shown once)."""

    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Store only the SHA-256 hex digest of a bearer token."""

    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def expiry_utc(*, hours: float) -> datetime:
    """Return an aware UTC expiry timestamp."""

    return datetime.now(UTC) + timedelta(hours=hours)
