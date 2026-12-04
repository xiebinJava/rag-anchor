"""Ranking helpers for hybrid retrieval fusion."""

from __future__ import annotations

import re
from collections.abc import Sequence

from rag_anchor.rag.models import RetrievedChunk
from rag_anchor.rag.retrieval import STOP_WORDS

# A rank-1 hit outweighs candidates ranked 11 or lower in both channels.
DEFAULT_RRF_K = 8
RRF_FUSION_VERSION = "rrf-v2"

# A question can use spaces for a field value written as an assignment in code.
_FIELD = r"(?<![a-z0-9_.-])([a-z_][a-z0-9_.-]*)"
_INTEGER = r"([0-9]+)(?![a-z0-9_]|[-./][0-9])"
_OPERATOR = r"(?:==?|[：:])"
_FIELD_VALUE_QUERY = re.compile(
    _FIELD + r"(?:[ \t]*" + _OPERATOR + r"[ \t]*|[ \t]+)" + _INTEGER, re.IGNORECASE
)
_FIELD_ASSIGNMENT = re.compile(
    _FIELD + r"[ \t]*" + _OPERATOR + r"[ \t]*" + _INTEGER, re.IGNORECASE
)
_PHRASE = re.compile(r"[a-z_][a-z0-9_]*|[\u3400-\u9fff]+")


def _phrases(text: str) -> set[str]:
    phrases: set[str] = set()
    for word in _PHRASE.findall(text.lower()):
        if word.isascii():
            if word not in STOP_WORDS:
                phrases.add(word)
        else:
            phrases.update(word[i : i + 2] for i in range(len(word) - 1))
    return phrases


def prioritize_field_values(
    question: str,
    ranked: tuple[RetrievedChunk, ...],
    vector: Sequence[RetrievedChunk],
    top_k: int,
) -> tuple[RetrievedChunk, ...]:
    """Preserve strong fusion hits and admit semantic and lexical field evidence."""

    protected = max(3, top_k - 2)
    if top_k <= protected:
        return ranked
    values = {
        (key.lower(), value) for key, value in _FIELD_VALUE_QUERY.findall(question)
    }
    if not values:
        return ranked
    tail = {
        item.chunk.chunk_id: item
        for item in ranked[protected:]
        if any(
            (key.lower(), value) in values
            for key, value in _FIELD_ASSIGNMENT.findall(item.chunk.text)
        )
    }
    if not tail:
        return ranked

    # The vector channel can establish one match even when its wording differs.
    semantic = next(
        (item.chunk.chunk_id for item in vector if item.chunk.chunk_id in tail), None
    )
    promoted = [tail.pop(semantic)] if semantic is not None else []
    if tail and len(promoted) < top_k - protected:
        # Prefer additional evidence matching the question beyond the field name.
        context = _phrases(question) - {key for key, _ in values}
        lexical = max(
            tail.values(),
            key=lambda item: (
                len(context & _phrases(item.chunk.text)),
                -len(item.chunk.text),
            ),
        )
        if context & _phrases(lexical.chunk.text):
            promoted.append(lexical)

    chosen = {item.chunk.chunk_id for item in promoted}
    return (
        *ranked[:protected],
        *promoted,
        *(item for item in ranked[protected:] if item.chunk.chunk_id not in chosen),
    )


def reciprocal_rank_fusion(
    ranked_lists: Sequence[Sequence[RetrievedChunk]],
    *,
    k: int = DEFAULT_RRF_K,
) -> tuple[RetrievedChunk, ...]:
    """Fuse ranked lists with Reciprocal Rank Fusion.

    Fusion weights are intentionally not exposed as public API fields; callers
    configure ``k`` only through internal construction.
    """

    if k <= 0:
        raise ValueError("rrf k must be positive")

    scores: dict[str, float] = {}
    exemplars: dict[str, RetrievedChunk] = {}
    for ranked in ranked_lists:
        for rank, item in enumerate(ranked, start=1):
            chunk_id = item.chunk.chunk_id
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + rank)
            previous = exemplars.get(chunk_id)
            if previous is None or item.score > previous.score:
                exemplars[chunk_id] = item

    ordered = sorted(
        scores.items(),
        key=lambda pair: (
            -pair[1],
            exemplars[pair[0]].chunk.position,
            pair[0],
        ),
    )
    return tuple(
        RetrievedChunk(chunk=exemplars[chunk_id].chunk, score=float(score))
        for chunk_id, score in ordered
    )
