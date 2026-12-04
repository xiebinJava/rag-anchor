"""Retrieval request/result contracts for scoped retrievers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from rag_anchor.rag.models import RetrievedChunk


@dataclass(frozen=True, slots=True)
class RetrievalRequest:
    """Scoped retrieval request used by vector, keyword, and hybrid retrievers."""

    question: str
    knowledge_base_id: str | None = None
    top_k: int = 5
    candidate_k: int = 20
    document_ids: tuple[str, ...] = ()
    active_only: bool = True


@dataclass(frozen=True, slots=True)
class RetrievalResult:
    """Ranked evidence plus retriever identity metadata."""

    items: tuple[RetrievedChunk, ...]
    retriever_version: str
    total_candidates: int
    no_match: bool


class Retriever(Protocol):
    """Return ranked evidence chunks for a scoped retrieval request."""

    def retrieve(self, request: RetrievalRequest) -> RetrievalResult: ...
