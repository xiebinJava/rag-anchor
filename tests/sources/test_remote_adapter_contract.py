"""Fixture remote adapter contract tests (no Postgres)."""

from __future__ import annotations

from pathlib import Path

import pytest

from rag_anchor.sources.contracts import AuthError, ScopeError
from rag_anchor.sources.remote import FixtureRemoteAdapter

FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "sync"
    / "demo-space"
    / "manifest.json"
)


def test_fixture_adapter_paginates_and_completes() -> None:
    adapter = FixtureRemoteAdapter.from_manifest(FIXTURE)
    first = adapter.list_document_refs(space_id="demo-space", root_id=None, cursor=None)
    assert len(first.items) == 2
    assert first.next_cursor == "2"
    assert first.complete is False
    second = adapter.list_document_refs(
        space_id="demo-space", root_id=None, cursor=first.next_cursor
    )
    assert len(second.items) == 1
    assert second.next_cursor is None
    assert second.complete is True
    doc = adapter.fetch_document(second.items[0])
    assert doc.external_id == "gamma.md"
    assert adapter.content_fingerprint(doc)


def test_fixture_adapter_scope_and_auth_fail_closed() -> None:
    adapter = FixtureRemoteAdapter.from_manifest(FIXTURE)
    with pytest.raises(ScopeError):
        adapter.list_document_refs(space_id="other-space", root_id=None, cursor=None)
    bad = FixtureRemoteAdapter.from_mapping(
        {
            "space_id": "x",
            "auth_error": True,
            "documents": [],
        }
    )
    with pytest.raises(AuthError):
        bad.list_document_refs(space_id="x", root_id=None, cursor=None)
