"""Fixture-backed remote adapter (no real tenant credentials)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rag_anchor.documents.models import SourceDocument
from rag_anchor.documents.parsers import content_hash
from rag_anchor.sources.contracts import (
    AuthError,
    DocumentRef,
    Page,
    ScopeError,
)

FIXTURE_SOURCE_TYPE = "fixture_remote"


@dataclass(frozen=True, slots=True)
class _FixtureDoc:
    external_id: str
    title: str
    content: str
    source_url: str
    updated_at: datetime | None


@dataclass(slots=True)
class FixtureRemoteAdapter:
    """Enumerate documents from a recorded fixture directory or in-memory set.

    Manifest schema (fixtures/sync/<space>/manifest.json)::

        {
          "space_id": "demo-space",
          "root_id": null,
          "page_size": 2,
          "complete": true,
          "documents": [
            {"external_id": "a.md", "title": "A", "content": "# A\\n", "source_url": ""}
          ]
        }
    """

    space_id: str
    documents: tuple[_FixtureDoc, ...]
    root_id: str | None = None
    page_size: int = 50
    complete: bool = True
    auth_error: bool = False
    scope_error: bool = False

    @classmethod
    def from_manifest(cls, path: Path) -> FixtureRemoteAdapter:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls.from_mapping(raw)

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> FixtureRemoteAdapter:
        docs: list[_FixtureDoc] = []
        for item in raw.get("documents", []):
            updated = item.get("updated_at")
            docs.append(
                _FixtureDoc(
                    external_id=str(item["external_id"]),
                    title=str(item.get("title") or item["external_id"]),
                    content=str(item.get("content") or ""),
                    source_url=str(item.get("source_url") or ""),
                    updated_at=(
                        datetime.fromisoformat(updated)
                        if isinstance(updated, str) and updated
                        else None
                    ),
                )
            )
        return cls(
            space_id=str(raw["space_id"]),
            root_id=raw.get("root_id"),
            page_size=int(raw.get("page_size") or 50),
            complete=bool(raw.get("complete", True)),
            auth_error=bool(raw.get("auth_error", False)),
            scope_error=bool(raw.get("scope_error", False)),
            documents=tuple(docs),
        )

    def list_document_refs(
        self,
        *,
        space_id: str,
        root_id: str | None,
        cursor: str | None,
    ) -> Page:
        if self.auth_error:
            raise AuthError("fixture auth failure")
        if self.scope_error or space_id != self.space_id:
            raise ScopeError(
                f"fixture scope mismatch: requested={space_id} allowed={self.space_id}"
            )
        if root_id != self.root_id and not (
            root_id is None and self.root_id in (None, "")
        ):
            # Allow both None/"" as unset.
            if (root_id or None) != (self.root_id or None):
                raise ScopeError(
                    f"fixture root mismatch: requested={root_id!r} "
                    f"allowed={self.root_id!r}"
                )
        start = int(cursor or "0")
        if start < 0:
            start = 0
        end = start + max(1, self.page_size)
        slice_docs = self.documents[start:end]
        items = tuple(
            DocumentRef(
                external_id=doc.external_id,
                title=doc.title,
                source_url=doc.source_url,
                content_fingerprint=content_hash(doc.content),
            )
            for doc in slice_docs
        )
        if end >= len(self.documents):
            return Page(items=items, next_cursor=None, complete=self.complete)
        return Page(items=items, next_cursor=str(end), complete=False)

    def fetch_document(self, ref: DocumentRef) -> SourceDocument:
        for doc in self.documents:
            if doc.external_id == ref.external_id:
                return SourceDocument(
                    source_type=FIXTURE_SOURCE_TYPE,
                    external_id=doc.external_id,
                    title=doc.title,
                    source_url=doc.source_url,
                    content=doc.content,
                    source_updated_at=doc.updated_at
                    or datetime(2026, 1, 1, tzinfo=UTC),
                    metadata={"space_id": self.space_id},
                )
        raise ScopeError(f"document not in fixture scope: {ref.external_id}")

    def content_fingerprint(self, doc: SourceDocument) -> str:
        return content_hash(doc.content)
