"""Password hashing unit tests."""

from __future__ import annotations

import pytest

from rag_anchor.auth.passwords import (
    hash_password,
    validate_password_strength,
    verify_password,
)


def test_hash_and_verify_roundtrip() -> None:
    encoded = hash_password("correct-horse-battery")
    assert encoded.startswith("scrypt$")
    assert verify_password("correct-horse-battery", encoded)
    assert not verify_password("wrong-password-here", encoded)


def test_rejects_placeholder_passwords() -> None:
    with pytest.raises(ValueError):
        validate_password_strength("replace-before-start")
    with pytest.raises(ValueError):
        hash_password("short")
