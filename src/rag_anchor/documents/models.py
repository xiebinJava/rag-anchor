"""Domain models for document ingestion (parse / chunk / stage)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal


@dataclass(frozen=True, slots=True)
class SourceDocument:
    """Raw document emitted by an ingestion knowledge source."""

    source_type: str
    external_id: str
    title: str
    source_url: str
    content: str
    source_updated_at: datetime | None
    metadata: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class DocumentSection:
    """A headed text block inside a parsed document."""

    heading_path: tuple[str, ...]
    text: str
    kind: str = "paragraph"
    source_location: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    """Structured document ready for chunking."""

    external_id: str
    title: str
    source_url: str
    sections: tuple[DocumentSection, ...]
    content_hash: str
    metadata: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class ChunkDraft:
    """A chunk candidate before persistence."""

    position: int
    text: str
    heading_path: tuple[str, ...]
    token_count: int
    metadata: Mapping[str, str]
    source_location: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class ReadyRevisionResult:
    """Outcome of a successful stage-only ingest."""

    document_id: str
    revision_id: str
    chunk_count: int
    status: Literal["ready"]
