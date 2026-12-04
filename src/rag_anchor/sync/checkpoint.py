"""Checkpoint helpers for incremental sync sweeps."""

from __future__ import annotations

from typing import Any, cast


def empty_checkpoint() -> dict[str, Any]:
    return {
        "cursor": None,
        "seen_external_ids": [],
        "complete": False,
        "pending_revision_ids": [],
    }


def merge_page(
    checkpoint: dict[str, Any],
    *,
    external_ids: list[str],
    next_cursor: str | None,
    complete: bool,
) -> dict[str, Any]:
    seen = list(checkpoint.get("seen_external_ids") or [])
    for external_id in external_ids:
        if external_id not in seen:
            seen.append(external_id)
    return {
        "cursor": next_cursor,
        "seen_external_ids": seen,
        "complete": bool(complete) and next_cursor is None,
        "pending_revision_ids": list(checkpoint.get("pending_revision_ids") or []),
    }


def seen_ids(checkpoint: dict[str, Any] | None) -> set[str]:
    if not checkpoint:
        return set()
    raw_obj = checkpoint.get("seen_external_ids")
    if not isinstance(raw_obj, list):
        return set()
    raw = cast(list[object], raw_obj)
    return {str(item) for item in raw}


def is_complete(checkpoint: dict[str, Any] | None) -> bool:
    if not checkpoint:
        return False
    return bool(checkpoint.get("complete")) and checkpoint.get("cursor") is None


def pending_revision_ids(checkpoint: dict[str, Any] | None) -> list[str]:
    """Revision ids staged ready for this sync_run (fail-closed cleanup set)."""

    if not checkpoint:
        return []
    raw_obj = checkpoint.get("pending_revision_ids")
    if not isinstance(raw_obj, list):
        return []
    raw = cast(list[object], raw_obj)
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        value = str(item)
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def with_pending_revision_ids(
    checkpoint: dict[str, Any], revision_ids: list[str]
) -> dict[str, Any]:
    """Return a copy of checkpoint with durable pending_revision_ids."""

    updated = dict(checkpoint)
    # Preserve order while deduplicating.
    ordered: list[str] = []
    seen: set[str] = set()
    for revision_id in revision_ids:
        if revision_id and revision_id not in seen:
            seen.add(revision_id)
            ordered.append(revision_id)
    updated["pending_revision_ids"] = ordered
    return updated
