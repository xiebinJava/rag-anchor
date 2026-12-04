"""Grounding helpers and FakeAnswerGenerator behavior."""

from __future__ import annotations

import pytest

from rag_anchor.config import get_settings
from rag_anchor.generation.citations import CitationValidationError
from rag_anchor.generation.fake import FakeAnswerGenerator
from rag_anchor.generation.grounding import (
    assert_publishable,
    filter_generated_to_evidence,
    ground_answer,
)
from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer, ValidatedAnswer
from rag_anchor.generation.provider import AnswerProviderError, build_answer_generator
from rag_anchor.rag.models import Chunk, RetrievedChunk


def _evidence(*ids: str) -> tuple[RetrievedChunk, ...]:
    items: list[RetrievedChunk] = []
    for index, chunk_id in enumerate(ids, start=1):
        items.append(
            RetrievedChunk(
                chunk=Chunk(
                    chunk_id=chunk_id,
                    document_id="doc",
                    title="Title",
                    source_url="fixture://doc",
                    text=f"text for {chunk_id}",
                    position=index,
                    revision_id="rev-active",
                ),
                score=float(len(ids) - index + 1),
            )
        )
    return tuple(items)


def test_fake_generator_is_deterministic_and_evidence_bounded() -> None:
    evidence = _evidence("a", "b")
    generator = FakeAnswerGenerator()

    first = generator.generate(AnswerRequest(question="q", evidence=evidence))
    second = generator.generate(AnswerRequest(question="q", evidence=evidence))

    assert first == second
    assert first.no_answer is False
    assert first.answer == "text for a"
    assert first.citation_chunk_ids == ("a",)
    assert "b" not in first.citation_chunk_ids


def test_fake_generator_empty_evidence_is_no_answer() -> None:
    generated = FakeAnswerGenerator().generate(AnswerRequest(question="q", evidence=()))
    assert generated.no_answer is True
    assert generated.answer is None
    assert generated.citation_chunk_ids == ()


def test_ground_answer_returns_validated_cited_subset() -> None:
    evidence = _evidence("a", "b", "c")
    validated = ground_answer(FakeAnswerGenerator(), "question", evidence)

    assert validated.no_answer is False
    assert validated.answer == "text for a"
    assert tuple(item.chunk.chunk_id for item in validated.cited_chunks) == ("a",)


def test_ground_answer_empty_evidence_short_circuits() -> None:
    validated = ground_answer(FakeAnswerGenerator(), "question", ())
    assert validated == ValidatedAnswer(answer=None, cited_chunks=(), no_answer=True)


class _FailingGenerator:
    model_key = "test-answer"
    generator_version = "test-v1"

    def generate(self, request: AnswerRequest) -> GeneratedAnswer:
        del request
        raise AnswerProviderError("upstream timeout")


def test_provider_failure_is_not_no_answer() -> None:
    with pytest.raises(AnswerProviderError, match="upstream timeout"):
        ground_answer(_FailingGenerator(), "question", _evidence("a"))


class _UnexpectedFaultGenerator:
    model_key = "test-answer"
    generator_version = "test-v1"

    def generate(self, request: AnswerRequest) -> GeneratedAnswer:
        del request
        raise RuntimeError("boom")


def test_unexpected_provider_fault_maps_to_answer_provider_error() -> None:
    with pytest.raises(AnswerProviderError, match="boom"):
        ground_answer(_UnexpectedFaultGenerator(), "question", _evidence("a"))


def test_assert_publishable_rejects_answer_without_citations() -> None:
    with pytest.raises(CitationValidationError):
        assert_publishable(
            ValidatedAnswer(answer="x", cited_chunks=(), no_answer=False)
        )


def test_filter_generated_to_evidence_intersects_ids() -> None:
    generated = GeneratedAnswer(
        answer="x",
        citation_chunk_ids=("a", "missing", "c"),
        no_answer=False,
        generator_version="t",
    )
    assert filter_generated_to_evidence(generated, _evidence("a", "c")) == (
        "a",
        "c",
    )


def test_build_answer_generator_defaults_to_fake() -> None:
    generator = build_answer_generator(get_settings())
    assert isinstance(generator, FakeAnswerGenerator)
