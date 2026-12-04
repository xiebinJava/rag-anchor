"""Answer generator protocol, errors, and factory seam."""

from __future__ import annotations

from typing import Protocol, cast

from rag_anchor.config import Settings
from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer


class AnswerProviderError(RuntimeError):
    """Raised when an answer provider fails or returns an illegal structure.

    Mapped to business code ``50202`` / HTTP 502. Must not be reported as
    a no-answer result.
    """


class AnswerGenerator(Protocol):
    """Generate a structured answer using only the supplied evidence."""

    model_key: str
    generator_version: str

    def generate(self, request: AnswerRequest) -> GeneratedAnswer: ...


def build_answer_generator(settings: Settings) -> AnswerGenerator:
    """Construct the configured answer generator.

    Fake remains the default. ``http_json`` is opt-in and fail-closed.
    """

    mode = settings.answer_provider
    if mode == "fake":
        from rag_anchor.generation.fake import FakeAnswerGenerator

        return cast(
            AnswerGenerator,
            FakeAnswerGenerator(
                model_key=settings.answer_model_key,
                generator_version=settings.answer_version,
            ),
        )
    if mode == "http_json":
        from rag_anchor.generation.remote import build_http_json_answer_generator

        return cast(
            AnswerGenerator,
            build_http_json_answer_generator(settings),
        )
    raise AnswerProviderError(
        f"unsupported answer provider {mode!r}; use 'fake' or 'http_json'"
    )
