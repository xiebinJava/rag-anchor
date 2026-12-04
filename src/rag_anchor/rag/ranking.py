"""Ranking helpers for hybrid retrieval fusion."""

from __future__ import annotations

from collections.abc import Sequence

from rag_anchor.rag.models import RetrievedChunk

DEFAULT_RRF_K = 60
RRF_FUSION_VERSION = "rrf-v1"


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
