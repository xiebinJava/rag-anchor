"""CitationValidator edge cases."""

from __future__ import annotations

import pytest

from rag_anchor.generation.citations import (
    CitationValidationError,
    DefaultCitationValidator,
)
from rag_anchor.generation.models import GeneratedAnswer
from rag_anchor.rag.models import Chunk, RetrievedChunk

GENERATOR_VERSION = "test-generator-v1"


def _chunk(
    chunk_id: str,
    *,
    revision_id: str = "rev-active",
    position: int = 1,
    text: str = "evidence text",
) -> RetrievedChunk:
    return RetrievedChunk(
        chunk=Chunk(
            chunk_id=chunk_id,
            document_id="doc-1",
            title="Doc",
            source_url="fixture://doc-1",
            text=text,
            position=position,
            revision_id=revision_id,
        ),
        score=1.0,
    )


def test_valid_citations_preserve_retrieval_order() -> None:
    evidence = (
        _chunk("c1", position=1, text="first"),
        _chunk("c2", position=2, text="second"),
        _chunk("c3", position=3, text="third"),
    )
    generated = GeneratedAnswer(
        answer="combined",
        citation_chunk_ids=("c3", "c1"),
        no_answer=False,
        generator_version=GENERATOR_VERSION,
    )

    validated = DefaultCitationValidator().validate(generated, evidence)

    assert validated.no_answer is False
    assert validated.answer == "combined"
    assert tuple(item.chunk.chunk_id for item in validated.cited_chunks) == (
        "c1",
        "c3",
    )


def test_unknown_citation_id_raises() -> None:
    evidence = (_chunk("c1"),)
    generated = GeneratedAnswer(
        answer="guess",
        citation_chunk_ids=("missing-id",),
        no_answer=False,
        generator_version=GENERATOR_VERSION,
    )

    with pytest.raises(CitationValidationError, match="not in retrieval evidence"):
        DefaultCitationValidator().validate(generated, evidence)


def test_citation_outside_retrieval_raises() -> None:
    evidence = (_chunk("in-scope"),)
    generated = GeneratedAnswer(
        answer="outside",
        citation_chunk_ids=("out-of-scope",),
        no_answer=False,
        generator_version=GENERATOR_VERSION,
    )

    with pytest.raises(CitationValidationError, match="not in retrieval evidence"):
        DefaultCitationValidator().validate(generated, evidence)


def test_stale_revision_raises() -> None:
    evidence = (_chunk("c1", revision_id="rev-old"),)
    generated = GeneratedAnswer(
        answer="stale",
        citation_chunk_ids=("c1",),
        no_answer=False,
        generator_version=GENERATOR_VERSION,
    )
    validator = DefaultCitationValidator(active_revision_ids=frozenset({"rev-active"}))

    with pytest.raises(CitationValidationError, match="stale revision"):
        validator.validate(generated, evidence)


def test_empty_evidence_returns_no_answer() -> None:
    generated = GeneratedAnswer(
        answer="should not publish",
        citation_chunk_ids=("c1",),
        no_answer=False,
        generator_version=GENERATOR_VERSION,
    )

    validated = DefaultCitationValidator().validate(generated, ())

    assert validated == validated.__class__(
        answer=None,
        cited_chunks=(),
        no_answer=True,
        generator_version=GENERATOR_VERSION,
    )


def test_explicit_no_answer() -> None:
    evidence = (_chunk("c1"),)
    generated = GeneratedAnswer(
        answer=None,
        citation_chunk_ids=(),
        no_answer=True,
        generator_version=GENERATOR_VERSION,
    )

    validated = DefaultCitationValidator().validate(generated, evidence)

    assert validated.no_answer is True
    assert validated.answer is None
    assert validated.cited_chunks == ()


def test_empty_generated_answer_becomes_no_answer() -> None:
    evidence = (_chunk("c1"),)
    generated = GeneratedAnswer(
        answer="   ",
        citation_chunk_ids=("c1",),
        no_answer=False,
        generator_version=GENERATOR_VERSION,
    )

    validated = DefaultCitationValidator().validate(generated, evidence)

    assert validated.no_answer is True
    assert validated.answer is None
    assert validated.cited_chunks == ()


def test_non_empty_answer_without_citations_raises() -> None:
    evidence = (_chunk("c1"),)
    generated = GeneratedAnswer(
        answer="unsupported claim",
        citation_chunk_ids=(),
        no_answer=False,
        generator_version=GENERATOR_VERSION,
    )

    with pytest.raises(CitationValidationError, match="at least one citation"):
        DefaultCitationValidator().validate(generated, evidence)
