"""Source adapter contracts for controlled remote sync."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from rag_anchor.documents.models import SourceDocument
from rag_anchor.jobs.retry import PermanentJobError


class ScopeError(PermanentJobError):
    """Remote scope/permission boundary failed (fail-closed)."""


class AuthError(PermanentJobError):
    """Remote authentication/authorization failed (fail-closed)."""


@dataclass(frozen=True, slots=True)
class DocumentRef:
    external_id: str
    title: str
    source_url: str = ""
    content_fingerprint: str | None = None


@dataclass(frozen=True, slots=True)
class Page:
    items: tuple[DocumentRef, ...]
    next_cursor: str | None
    complete: bool


class SourceAdapter(Protocol):
    """List and fetch documents within an explicit space/root scope."""

    def list_document_refs(
        self,
        *,
        space_id: str,
        root_id: str | None,
        cursor: str | None,
    ) -> Page: ...

    def fetch_document(self, ref: DocumentRef) -> SourceDocument: ...

    def content_fingerprint(self, doc: SourceDocument) -> str: ...
