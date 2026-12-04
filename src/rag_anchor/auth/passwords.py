"""Password hashing helpers (stdlib scrypt; no plaintext storage)."""

from __future__ import annotations

import hashlib
import hmac
import secrets

_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 64
_SALT_BYTES = 16
_MIN_PASSWORD_LENGTH = 12
_FORBIDDEN_PLACEHOLDERS = frozenset(
    {
        "",
        "replace-before-start",
        "changeme",
        "password",
        "admin",
        "admin123",
        "rag_anchor_local_dev_only",
    }
)


def validate_password_strength(password: str) -> None:
    """Reject empty, short, or known placeholder passwords."""

    cleaned = password.strip()
    forbidden = cleaned.lower() in _FORBIDDEN_PLACEHOLDERS
    if forbidden or password in _FORBIDDEN_PLACEHOLDERS:
        raise ValueError("password is too weak or is a documented placeholder")
    if len(password) < _MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {_MIN_PASSWORD_LENGTH} characters")


def hash_password(password: str) -> str:
    """Return a portable ``scrypt$salt_hex$hash_hex`` string."""

    validate_password_strength(password)
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    """Constant-time verify against ``hash_password`` output."""

    try:
        algo, salt_hex, digest_hex = encoded.split("$", 2)
    except ValueError:
        return False
    if algo != "scrypt":
        return False
    try:
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except ValueError:
        return False
    actual = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return hmac.compare_digest(actual, expected)
