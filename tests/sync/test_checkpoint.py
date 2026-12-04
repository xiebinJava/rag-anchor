"""Checkpoint helpers (no Postgres)."""

from __future__ import annotations

from rag_anchor.sync.checkpoint import empty_checkpoint, is_complete, merge_page


def test_checkpoint_merge_and_complete_flag() -> None:
    cp = empty_checkpoint()
    cp = merge_page(cp, external_ids=["a"], next_cursor="1", complete=False)
    assert is_complete(cp) is False
    cp = merge_page(cp, external_ids=["b"], next_cursor=None, complete=True)
    assert is_complete(cp) is True
    assert set(cp["seen_external_ids"]) == {"a", "b"}


def test_pending_revision_ids_round_trip() -> None:
    from rag_anchor.sync.checkpoint import (
        empty_checkpoint,
        pending_revision_ids,
        with_pending_revision_ids,
    )

    cp = empty_checkpoint()
    assert pending_revision_ids(cp) == []
    cp = with_pending_revision_ids(cp, ["r1", "r1", "r2"])
    assert pending_revision_ids(cp) == ["r1", "r2"]
