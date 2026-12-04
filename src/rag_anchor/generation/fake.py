"""Deterministic Fake AnswerGenerator for tests and CI.

Uses only the evidence supplied in ``AnswerRequest``. Does not query a
database or read documents outside that evidence. Output is structured so
citation IDs can be validated before the HTTP response is built.
"""

from __future__ import annotations

from dataclasses import dataclass

from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer
from rag_anchor.providers.identity import fake_evidence

DEFAULT_FAKE_GENERATOR_VERSION = "fake-answer-v1"
DEFAULT_FAKE_MODEL_KEY = "fake-answer"


@dataclass(slots=True)
class FakeAnswerGenerator:
    """Evidence-grounded deterministic answerer for offline verification."""

    model_key: str = DEFAULT_FAKE_MODEL_KEY
    generator_version: str = DEFAULT_FAKE_GENERATOR_VERSION

    def generate(self, request: AnswerRequest) -> GeneratedAnswer:
        if not request.evidence:
            return GeneratedAnswer(
                answer=None,
                citation_chunk_ids=(),
                no_answer=True,
                generator_version=self.generator_version,
                model_evidence=fake_evidence(
                    "answer", self.model_key, self.generator_version
                ),
            )

        top = request.evidence[0]
        # Cite only the chunk that supports the returned answer text — not the
        # full retrieval candidate list.
        return GeneratedAnswer(
            answer=top.chunk.text,
            citation_chunk_ids=(top.chunk.chunk_id,),
            no_answer=False,
            generator_version=self.generator_version,
            model_evidence=fake_evidence(
                "answer", self.model_key, self.generator_version
            ),
        )
