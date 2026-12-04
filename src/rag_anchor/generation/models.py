"""Domain models for answer generation and citation validation."""

from __future__ import annotations

from dataclasses import dataclass

from rag_anchor.providers.identity import ModelEvidence
from rag_anchor.rag.models import RetrievedChunk


@dataclass(frozen=True, slots=True)
class AnswerRequest:
    """Evidence-bounded request passed to an answer generator."""

    question: str
    evidence: tuple[RetrievedChunk, ...]
    max_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class GeneratedAnswer:
    """Structured generator output before citation validation."""

    answer: str | None
    citation_chunk_ids: tuple[str, ...]
    no_answer: bool
    generator_version: str
    model_evidence: ModelEvidence | None = None


@dataclass(frozen=True, slots=True)
class ValidatedAnswer:
    """Answer after citations are intersected with retrieval evidence."""

    answer: str | None
    cited_chunks: tuple[RetrievedChunk, ...]
    no_answer: bool
    generator_version: str | None = None
    model_evidence: ModelEvidence | None = None
