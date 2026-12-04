"""Citation validation against the current retrieval evidence."""

from __future__ import annotations

from dataclasses import dataclass

from rag_anchor.generation.models import GeneratedAnswer, ValidatedAnswer
from rag_anchor.rag.models import RetrievedChunk


class CitationValidationError(RuntimeError):
    """Raised when citations cannot be published safely.

    Mapped to business code ``50001`` / HTTP 500. Must not be reported as
    a no-answer result.
    """


@dataclass(frozen=True, slots=True)
class DefaultCitationValidator:
    """Keep only citation IDs that appear in the current retrieval evidence.

    Unknown IDs, IDs outside the retrieval result, and stale revisions raise
    ``CitationValidationError`` so a non-empty answer is never published with
    unresolved references. Validated citations preserve retrieval order.

    When ``active_revision_ids`` is set, cited evidence whose ``revision_id``
    is not in that set is rejected as stale.
    """

    active_revision_ids: frozenset[str] | None = None

    def validate(
        self,
        answer: GeneratedAnswer,
        evidence: tuple[RetrievedChunk, ...],
    ) -> ValidatedAnswer:
        if answer.no_answer:
            return ValidatedAnswer(
                answer=None,
                cited_chunks=(),
                no_answer=True,
                generator_version=answer.generator_version,
            )

        if not evidence:
            return ValidatedAnswer(
                answer=None,
                cited_chunks=(),
                no_answer=True,
                generator_version=answer.generator_version,
            )

        text = (answer.answer or "").strip()
        if not text:
            # Empty generated answer without an explicit no-answer flag is
            # treated as insufficient evidence, not a provider failure.
            return ValidatedAnswer(
                answer=None,
                cited_chunks=(),
                no_answer=True,
                generator_version=answer.generator_version,
            )

        evidence_by_id = {item.chunk.chunk_id: item for item in evidence}
        cited_ids = answer.citation_chunk_ids
        if not cited_ids:
            raise CitationValidationError(
                "non-empty answer requires at least one citation_chunk_id"
            )

        for chunk_id in cited_ids:
            item = evidence_by_id.get(chunk_id)
            if item is None:
                raise CitationValidationError(
                    f"citation chunk_id not in retrieval evidence: {chunk_id}"
                )
            if (
                self.active_revision_ids is not None
                and item.chunk.revision_id not in self.active_revision_ids
            ):
                raise CitationValidationError(
                    f"citation chunk_id has stale revision: {chunk_id} "
                    f"(revision_id={item.chunk.revision_id!r})"
                )

        selected = set(cited_ids)
        # Preserve retrieval order; drop duplicates while keeping first seen.
        cited_chunks = tuple(
            item for item in evidence if item.chunk.chunk_id in selected
        )
        if not cited_chunks:
            raise CitationValidationError(
                "non-empty answer produced no validated citations"
            )

        return ValidatedAnswer(
            answer=text,
            cited_chunks=cited_chunks,
            no_answer=False,
            generator_version=answer.generator_version,
        )
