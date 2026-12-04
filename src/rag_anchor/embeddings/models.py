"""Domain models for embedding index builds."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class IndexResult:
    """Outcome of building (and optionally publishing) a KB index snapshot."""

    index_version_id: str
    knowledge_base_id: str
    embedding_version: str
    document_count: int
    chunk_count: int
    embedding_count: int
    published: bool
