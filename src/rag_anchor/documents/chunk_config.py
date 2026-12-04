"""Chunk configuration, hashing, and the M1 TokenCounter implementation."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Literal, Protocol, cast


class TokenCounter(Protocol):
    """Count tokens for chunk sizing. Implementations must be deterministic."""

    def count(self, text: str) -> int: ...


# TokenCounter choice for M1 Task 3:
# ``RegexWordTokenCounter`` (algorithm id: ``regex_word_v1``).
# - Each CJK Unified Ideograph / kana / Hangul syllable = 1 token
# - Each contiguous Latin/digit word (optional internal apostrophe) = 1 token
# - Pure whitespace and lone punctuation are NOT tokens
# - Never falls back to ``len(text)`` character counts
_TOKEN_PATTERN = re.compile(
    r"[一-鿿㐀-䶿豈-﫿]"
    r"|[぀-ゟ゠-ヿ]"
    r"|[가-힯]"
    r"|[A-Za-z0-9]+(?:['’][A-Za-z0-9]+)*"
)


def tokenize(text: str) -> list[str]:
    """Return the ordered token strings used by ``regex_word_v1``."""

    if not text:
        return []
    return _TOKEN_PATTERN.findall(text)


def token_starts(text: str) -> list[int]:
    """Offsets of the tokens counted by the default TokenCounter."""
    return [match.start() for match in _TOKEN_PATTERN.finditer(text)]


@dataclass(frozen=True, slots=True)
class RegexWordTokenCounter:
    """Deterministic Unicode word/CJK token counter (``regex_word_v1``)."""

    algorithm: str = "regex_word_v1"

    def count(self, text: str) -> int:
        return len(tokenize(text))


@dataclass(frozen=True, slots=True)
class ChunkConfig:
    """Global chunking parameters applied at ingest/index build time."""

    target_tokens: int = 512
    overlap_tokens: int = 64
    min_tokens: int = 80
    max_tokens: int = 800
    strategy: Literal["structure"] = "structure"

    def __post_init__(self) -> None:
        for name in (
            "target_tokens",
            "overlap_tokens",
            "min_tokens",
            "max_tokens",
        ):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.overlap_tokens >= self.target_tokens:
            raise ValueError("overlap_tokens must be < target_tokens")
        if self.target_tokens > self.max_tokens:
            raise ValueError("target_tokens must be <= max_tokens")
        if self.min_tokens > self.max_tokens:
            raise ValueError("min_tokens must be <= max_tokens")
        if self.strategy != "structure":
            raise ValueError("only strategy='structure' is supported in M1")

    def to_json_dict(self) -> dict[str, object]:
        """Return the complete config JSON used for persistence and replay."""

        return {
            "target_tokens": self.target_tokens,
            "overlap_tokens": self.overlap_tokens,
            "min_tokens": self.min_tokens,
            "max_tokens": self.max_tokens,
            "strategy": self.strategy,
            "token_counter": "regex_word_v1",
        }

    def stable_hash(self) -> str:
        """Return a stable hash of this config for revision identity.

        Hashes ``to_json_dict()`` with the historical JSON encoding so existing
        ``chunk_config_hash`` values remain byte-identical.
        """

        encoded = json.dumps(self.to_json_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def as_metadata(self) -> dict[str, str]:
        data = asdict(self)
        return {key: str(value) for key, value in data.items()}


def default_token_counter() -> RegexWordTokenCounter:
    """Return the single concrete TokenCounter used by M1."""

    return RegexWordTokenCounter()


_CHUNK_CONFIG_JSON_KEYS = (
    "target_tokens",
    "overlap_tokens",
    "min_tokens",
    "max_tokens",
    "strategy",
    "token_counter",
)


def _require_json_int(payload: Mapping[str, object], key: str) -> int:
    """Require a real JSON integer (reject bool/str/float via type check)."""

    if key not in payload:
        raise KeyError(key)
    value = payload[key]
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{key} must be a JSON integer")
    return value


def chunk_config_from_json(payload: Mapping[str, object]) -> ChunkConfig:
    """Rebuild a ChunkConfig from persisted JSON without a second hash format.

    Requires the complete ``to_json_dict()`` key set with exact types. Missing
    keys, stringy/float/bool numerics, wrong ``strategy``, or wrong
    ``token_counter`` all raise so callers cannot treat partial history as
    replayable.
    """

    for key in _CHUNK_CONFIG_JSON_KEYS:
        if key not in payload:
            raise KeyError(key)

    strategy = payload["strategy"]
    if strategy != "structure":
        raise ValueError("only strategy='structure' is supported")

    token_counter = payload["token_counter"]
    if token_counter != "regex_word_v1":
        raise ValueError("only token_counter='regex_word_v1' is supported")

    return ChunkConfig(
        target_tokens=_require_json_int(payload, "target_tokens"),
        overlap_tokens=_require_json_int(payload, "overlap_tokens"),
        min_tokens=_require_json_int(payload, "min_tokens"),
        max_tokens=_require_json_int(payload, "max_tokens"),
        strategy="structure",
    )


def is_chunk_config_replayable(
    chunk_config_json: object | None,
    chunk_config_hash: str | None,
) -> bool:
    """Return True only when persisted JSON rebuilds to the stored hash.

    Incomplete fields, wrong types, non-mapping payloads, null JSON, or a
    hash mismatch all yield False so callers never treat partial history as
    replayable.
    """

    if chunk_config_json is None or chunk_config_hash is None:
        return False
    if not isinstance(chunk_config_json, dict):
        return False
    try:
        restored = chunk_config_from_json(cast(Mapping[str, object], chunk_config_json))
        return restored.stable_hash() == chunk_config_hash
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
