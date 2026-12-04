"""Explicit two-question splitting and fair fusion across query lanes."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace
from itertools import islice, zip_longest

from rag_anchor.rag.models import RetrievedChunk
from rag_anchor.rag.retrieval_models import RetrievalResult

_QUOTED = re.compile(r'`[^`]*`|「[^」]*」|『[^』]*』|“[^”]*”|"[^"]*"')
_QUESTION_MARK = re.compile("[？?]")
AUTOMATIC_TOP5_VERSION = "subqueries-v4+distinct-evidence-v1"


def split_explicit_questions(question: str) -> tuple[str, ...]:
    question = question.strip()
    masked = _QUOTED.sub(lambda match: " " * len(match[0]), question)
    ends = [mark.end() for mark in _QUESTION_MARK.finditer(masked)]
    if len(ends) != 2 or question[ends[-1] :].strip():
        return ()
    parts = (question[: ends[0]].strip(), question[ends[0] :].strip())
    if parts[0] == parts[1] or not all(12 <= len(part) <= 180 for part in parts):
        return ()
    return parts


def merge_subquery_results(
    original: RetrievalResult,
    auxiliary: Sequence[RetrievalResult],
    top_k: int,
    *,
    preserve_original: bool = True,
    prioritize_subquestions: bool = False,
    reserve_distinct_evidence: bool = False,
) -> RetrievalResult:
    # Scores from different queries do not share a common scale.
    lanes = (*auxiliary, original)
    top5_priority = (
        prioritize_subquestions
        and preserve_original
        and top_k == 5
        and len(auxiliary) == 2
    )
    unique: dict[str, RetrievedChunk] = {}
    if preserve_original and top_k > 0:
        # Hold one slot per auxiliary query when the budget permits, and protect
        # at least the best original hit. Missing or duplicate hits free slots.
        original_count = max(1, top_k - len(auxiliary))
        for hit in original.items[:original_count]:
            unique.setdefault(hit.chunk.chunk_id, hit)
    for row in zip_longest(*(result.candidates for result in lanes)):
        for item in row:
            if item is not None:
                unique.setdefault(item.chunk.chunk_id, item)
    if top5_priority:
        # Protect the original head, then give each subquestion two chances.
        preferred = {hit.chunk.chunk_id: hit for hit in original.items[:1]}
        for row in zip_longest(
            auxiliary[0].candidates[:2], auxiliary[1].candidates[:2]
        ):
            for item in row:
                if item is not None:
                    preferred.setdefault(item.chunk.chunk_id, item)
        for chunk_id, item in unique.items():
            preferred.setdefault(chunk_id, item)
        # Reordering the same evidence adds no coverage and can change an answer.
        if set(islice(preferred, top_k)) != set(islice(unique, top_k)):
            unique = preferred
        unique = _reserve_overlapping_subquestion(unique, original, auxiliary, top_k)
        if reserve_distinct_evidence:
            unique = _reserve_distinct_evidence(unique, original, auxiliary, top_k)
    candidates = tuple(unique.values())
    version = original.retriever_version
    if preserve_original and auxiliary:
        fusion_version = "subqueries-v4" if top5_priority else "subqueries-v2"
        if top5_priority and reserve_distinct_evidence:
            fusion_version = AUTOMATIC_TOP5_VERSION
        version = f"{version}+{fusion_version}"
    return replace(
        original,
        candidates=candidates,
        items=candidates[:top_k],
        no_match=not candidates,
        total_candidates=len(candidates),
        query_count=len(lanes),
        retriever_version=version,
    )


def _reserve_overlapping_subquestion(
    ranked: dict[str, RetrievedChunk],
    original: RetrievalResult,
    auxiliary: Sequence[RetrievalResult],
    top_k: int,
) -> dict[str, RetrievedChunk]:
    """Spend one fallback slot on a distinct, corroborated subquestion hit."""
    selected = tuple(islice(ranked, top_k))
    if len(selected) < top_k:
        return ranked

    original_head = {hit.chunk.chunk_id for hit in original.items[:1]}
    original_shortlist = {
        hit.chunk.chunk_id for hit in original.candidates[: 2 * top_k]
    }
    heads = tuple(
        {hit.chunk.chunk_id for hit in lane.candidates[:2]} for lane in auxiliary
    )
    protected = (
        heads[0]
        | heads[1]
        | {hit.chunk.chunk_id for hit in original.items[: top_k - len(auxiliary)]}
    )
    if selected[-1] in protected:
        return ranked

    for lane, other_heads in zip(auxiliary, reversed(heads), strict=True):
        top_two = lane.candidates[:2]
        if len(top_two) < 2 or any(
            hit.chunk.chunk_id not in original_head | other_heads for hit in top_two
        ):
            continue
        for hit in lane.candidates[2:4]:
            chunk_id = hit.chunk.chunk_id
            if (
                chunk_id in original_shortlist
                and chunk_id not in selected
                and chunk_id not in other_heads
            ):
                return {
                    **{item_id: ranked[item_id] for item_id in selected[:-1]},
                    chunk_id: ranked[chunk_id],
                    **ranked,
                }
    return ranked


def _reserve_distinct_evidence(
    ranked: dict[str, RetrievedChunk],
    original: RetrievalResult,
    auxiliary: Sequence[RetrievalResult],
    top_k: int,
) -> dict[str, RetrievedChunk]:
    """Use one slot for a near miss supported by the original and one lane."""
    selected = tuple(islice(ranked, top_k))
    if len(selected) < top_k:
        return ranked
    selected_ids = set(selected)
    original_ranks = {
        item.chunk.chunk_id: rank
        for rank, item in enumerate(original.candidates[: 2 * top_k], 1)
    }
    protected = {item.chunk.chunk_id for item in original.items[:1]}
    proposals: list[tuple[int, int, str]] = []
    for lane, other in zip(auxiliary, reversed(auxiliary), strict=True):
        protected.update(item.chunk.chunk_id for item in lane.candidates[:1])
        common = {item.chunk.chunk_id for item in other.candidates[: 2 * top_k]}
        focused = {
            item.chunk.chunk_id: rank
            for rank, item in enumerate(lane.candidates[:top_k], 1)
            if item.chunk.chunk_id in original_ranks
            and item.chunk.chunk_id not in common
        }
        covered = selected_ids.intersection(focused)
        if covered:
            protected.update(covered)
            continue
        for chunk_id, rank in focused.items():
            proposals.append((rank + original_ranks[chunk_id], rank, chunk_id))

    replaceable = selected_ids.difference(protected)
    if not proposals or not replaceable:
        return ranked
    _, _, promoted = min(proposals)
    displaced = next(
        chunk_id for chunk_id in reversed(selected) if chunk_id in replaceable
    )
    return {
        **{
            chunk_id: ranked[chunk_id] for chunk_id in selected if chunk_id != displaced
        },
        promoted: ranked[promoted],
        **ranked,
    }
