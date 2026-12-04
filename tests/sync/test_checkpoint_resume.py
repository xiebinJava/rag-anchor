"""Unit tests for sync checkpoint resume selection helpers."""

from __future__ import annotations

from rag_anchor.sync.checkpoint import empty_checkpoint, is_complete, merge_page


def test_incomplete_checkpoint_not_complete_after_partial_page() -> None:
    cp = empty_checkpoint()
    cp = merge_page(cp, external_ids=["a", "b"], next_cursor="p2", complete=False)
    assert is_complete(cp) is False
    assert cp["cursor"] == "p2"
    assert set(cp["seen_external_ids"]) == {"a", "b"}


def test_complete_checkpoint_clears_cursor() -> None:
    cp = empty_checkpoint()
    cp = merge_page(cp, external_ids=["a"], next_cursor=None, complete=True)
    assert is_complete(cp) is True
    assert cp["cursor"] is None
