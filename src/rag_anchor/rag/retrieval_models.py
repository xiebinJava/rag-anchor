"""Retrieval request/result contracts for scoped retrievers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from rag_anchor.providers.identity import ModelEvidence
from rag_anchor.rag.models import RetrievedChunk


@dataclass(frozen=True, slots=True)
class AutomaticRetrieval:
    """A validated console-only candidate, pinned to an approved index."""

    index_id: str
    queries: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RetrievalRequest:
    """Scoped retrieval request used by vector, keyword, and hybrid retrievers."""

    question: str
    knowledge_base_id: str | None = None
    top_k: int = 5
    candidate_k: int = 20
    document_ids: tuple[str, ...] = ()
    active_only: bool = True
    subquery_pilot: bool = False
    automatic_retrieval: AutomaticRetrieval | None = None


@dataclass(frozen=True, slots=True)
class RetrievalResult:
    """Ranked evidence plus retriever identity metadata."""

    items: tuple[RetrievedChunk, ...]
    retriever_version: str
    total_candidates: int
    no_match: bool
    embedding_evidence: ModelEvidence | None = None
    index_id: str | None = None
    snapshot_digest: str | None = None
    candidates: tuple[RetrievedChunk, ...] = ()
    query_count: int = 1


class Retriever(Protocol):
    """Return ranked evidence chunks for a scoped retrieval request."""

    def retrieve(self, request: RetrievalRequest) -> RetrievalResult: ...
