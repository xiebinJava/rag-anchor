"""Answer generator protocol, errors, and factory seam."""

from __future__ import annotations

from typing import Protocol, cast

from rag_anchor.config import Settings
from rag_anchor.fingerprints import canonical_digest
from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer
from rag_anchor.providers.identity import ModelEvidence


class AnswerProviderError(RuntimeError):
    """Raised when an answer provider fails or returns an illegal structure.

    Mapped to business code ``50202`` / HTTP 502. Must not be reported as
    a no-answer result.
    """

    def __init__(self, message: str, *, reason: str = "generation_failed") -> None:
        super().__init__(message)
        self.reason = reason
        self.model_evidence: ModelEvidence | None = None


def answer_configuration(settings: Settings) -> str:
    if settings.answer_provider == "openai":
        from rag_anchor.generation.openai import openai_answer_configuration

        return canonical_digest(openai_answer_configuration())
    return _declared_answer_configuration(
        settings.answer_provider, settings.answer_version
    )


def _declared_answer_configuration(provider: str, version: str) -> str:
    return canonical_digest([provider, version, "evidence-bounded-v1"])


def answer_configuration_has_proof(digest: str, declared_version: str) -> bool:
    # The gateway digest identifies the declaration. Effective prompts and
    # generation parameters are controlled by the gateway and aren't observed.
    return bool(digest) and digest != _declared_answer_configuration(
        "http_json", declared_version
    )


class AnswerGenerator(Protocol):
    """Generate a structured answer using only the supplied evidence."""

    model_key: str
    generator_version: str

    def generate(self, request: AnswerRequest) -> GeneratedAnswer: ...


def build_answer_generator(settings: Settings) -> AnswerGenerator:
    """Construct the configured answer generator.

    Fake is the default. Each remote adapter requires explicit configuration.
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
    if mode == "openai":
        from rag_anchor.generation.openai import build_openai_answer_generator

        return build_openai_answer_generator(settings)
    raise AnswerProviderError(
        f"unsupported answer provider {mode!r}; use 'fake', 'http_json', or 'openai'"
    )
