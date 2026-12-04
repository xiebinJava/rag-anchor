"""Application-facing upload preview and commit source models."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from rag_anchor.documents.chunk_config import ChunkConfig


@dataclass(frozen=True, slots=True)
class PreviewRecord:
    """Owned upload preview metadata (raw bytes stay in the database)."""

    id: str
    admin_id: str
    knowledge_base_id: str
    filename: str
    content_hash: str
    config: ChunkConfig
    config_hash: str
    status: str
    expires_at: datetime
    media_type: str | None = None
    title: str | None = None
    source_url: str | None = None


@dataclass(frozen=True, slots=True)
class UploadedSource:
    """Decoded upload payload ready for ingestion as source_type=upload."""

    external_id: str
    title: str
    source_url: str
    content: str
    content_hash: str
    source_updated_at: datetime | None
    metadata: Mapping[str, str]
