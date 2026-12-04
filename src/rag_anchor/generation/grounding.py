"""Grounding helpers that keep answers tied to validated citations."""

from __future__ import annotations

from dataclasses import replace

from rag_anchor.generation.citations import (
    CitationValidationError,
    DefaultCitationValidator,
)
from rag_anchor.generation.models import GeneratedAnswer, ValidatedAnswer
from rag_anchor.generation.provider import AnswerGenerator, AnswerProviderError
from rag_anchor.rag.models import RetrievedChunk


def ground_answer(
    generator: AnswerGenerator,
    question: str,
    evidence: tuple[RetrievedChunk, ...],
    *,
    validator: DefaultCitationValidator | None = None,
    max_tokens: int | None = None,
) -> ValidatedAnswer:
    """Generate then validate; map empty/insufficient evidence to no-answer.

    Provider and citation failures propagate as their domain errors and must
    not be rewritten into no-answer.
    """

    from rag_anchor.generation.models import AnswerRequest

    if not evidence:
        return ValidatedAnswer(answer=None, cited_chunks=(), no_answer=True)

    citation_validator = validator or DefaultCitationValidator()
    try:
        generated = generator.generate(
            AnswerRequest(
                question=question,
                evidence=evidence,
                max_tokens=max_tokens,
            )
        )
    except AnswerProviderError:
        raise
    except Exception as exc:  # noqa: BLE001 — normalize unexpected provider faults
        raise AnswerProviderError(str(exc)) from exc

    return replace(
        citation_validator.validate(generated, evidence),
        model_evidence=generated.model_evidence,
    )


def assert_publishable(validated: ValidatedAnswer) -> ValidatedAnswer:
    """Ensure a non-empty answer always carries at least one validated citation."""

    if validated.no_answer:
        if validated.answer is not None and str(validated.answer).strip():
            raise CitationValidationError(
                "no-answer results must not publish answer text"
            )
        if validated.cited_chunks:
            raise CitationValidationError(
                "no-answer results must not publish citations"
            )
        return validated

    if not (validated.answer and str(validated.answer).strip()):
        raise CitationValidationError("publishable answer text is required")
    if not validated.cited_chunks:
        raise CitationValidationError(
            "publishable answers require at least one validated citation"
        )
    return validated


def filter_generated_to_evidence(
    answer: GeneratedAnswer,
    evidence: tuple[RetrievedChunk, ...],
) -> tuple[str, ...]:
    """Return citation IDs that intersect the current retrieval evidence."""

    allowed = {item.chunk.chunk_id for item in evidence}
    return tuple(
        chunk_id for chunk_id in answer.citation_chunk_ids if chunk_id in allowed
    )
