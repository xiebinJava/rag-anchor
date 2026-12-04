"""Provider configuration defaults and fail-closed http_json validation."""

from __future__ import annotations

import pytest

from rag_anchor.config import (
    ProviderConfigError,
    Settings,
    get_settings,
)
from rag_anchor.generation.openai import OpenAIAnswerGenerator
from rag_anchor.generation.provider import build_answer_generator


def test_fake_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RAG_ANCHOR_EMBEDDING_PROVIDER", raising=False)
    monkeypatch.delenv("RAG_ANCHOR_ANSWER_PROVIDER", raising=False)
    settings = get_settings()
    assert settings.embedding_provider == "fake"
    assert settings.answer_provider == "fake"


def test_explicit_http_json_embedding_requires_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RAG_ANCHOR_EMBEDDING_PROVIDER", "http_json")
    monkeypatch.delenv("RAG_ANCHOR_EMBEDDING_ENDPOINT", raising=False)
    monkeypatch.delenv("RAG_ANCHOR_EMBEDDING_TOKEN", raising=False)
    with pytest.raises(ProviderConfigError, match="EMBEDDING_ENDPOINT"):
        get_settings()


def test_http_json_embedding_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAG_ANCHOR_EMBEDDING_PROVIDER", "http_json")
    monkeypatch.setenv("RAG_ANCHOR_EMBEDDING_ENDPOINT", "https://example.invalid/emb")
    monkeypatch.setenv("RAG_ANCHOR_EMBEDDING_TOKEN", "secret-token")
    monkeypatch.setenv("RAG_ANCHOR_EMBEDDING_MODEL_KEY", "remote-emb")
    monkeypatch.setenv("RAG_ANCHOR_EMBEDDING_VERSION", "remote-v1")
    monkeypatch.setenv("RAG_ANCHOR_EMBEDDING_DIMENSIONS", "8")
    settings = get_settings()
    assert settings.embedding_provider == "http_json"
    assert settings.embedding_max_retries == 2
    assert settings.embedding_remote_batch_size == 32


def test_http_json_answer_requires_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_PROVIDER", "http_json")
    monkeypatch.delenv("RAG_ANCHOR_ANSWER_ENDPOINT", raising=False)
    with pytest.raises(ProviderConfigError, match="ANSWER_ENDPOINT"):
        get_settings()


def test_http_json_answer_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_PROVIDER", "http_json")
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_ENDPOINT", "https://example.invalid/ans")
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_TOKEN", "answer-secret")
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_MODEL_KEY", "remote-ans")
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_VERSION", "remote-ans-v1")
    settings = get_settings()
    assert settings.answer_provider == "http_json"
    assert settings.answer_model_key == "remote-ans"


def test_invalid_timeout_rejected() -> None:
    with pytest.raises(ProviderConfigError, match="CONNECT_TIMEOUT"):
        Settings(
            database_url="postgresql+psycopg://x",
            embedding_provider="http_json",
            embedding_endpoint="https://example.invalid/e",
            embedding_token="t",
            embedding_model_key="m",
            embedding_version="v",
            embedding_dimensions=8,
            embedding_connect_timeout_seconds=0,
        )


def test_invalid_retry_rejected() -> None:
    with pytest.raises(ProviderConfigError, match="MAX_RETRIES"):
        Settings(
            database_url="postgresql+psycopg://x",
            embedding_provider="http_json",
            embedding_endpoint="https://example.invalid/e",
            embedding_token="t",
            embedding_model_key="m",
            embedding_version="v",
            embedding_dimensions=8,
            embedding_max_retries=5,
        )


def test_embedding_and_answer_settings_are_independent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RAG_ANCHOR_EMBEDDING_PROVIDER", "fake")
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_PROVIDER", "http_json")
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_ENDPOINT", "https://example.invalid/ans")
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_TOKEN", "answer-secret")
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_MODEL_KEY", "remote-ans")
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_VERSION", "remote-ans-v1")
    settings = get_settings()
    assert settings.embedding_provider == "fake"
    assert settings.answer_provider == "http_json"


def test_invalid_remote_config_does_not_fallback_to_fake() -> None:
    with pytest.raises(ProviderConfigError):
        Settings(
            database_url="postgresql+psycopg://x",
            embedding_provider="http_json",
            embedding_endpoint=None,
            embedding_token=None,
            embedding_model_key="m",
            embedding_version="v",
            embedding_dimensions=8,
        )


def test_answer_missing_token_does_not_fallback() -> None:
    with pytest.raises(ProviderConfigError):
        Settings(
            database_url="postgresql+psycopg://x",
            answer_provider="http_json",
            answer_endpoint="https://example.invalid/a",
            answer_token=None,
            answer_model_key="m",
            answer_version="v",
        )


@pytest.mark.parametrize("mode", ["http_json", "openai"])
def test_remote_embedding_does_not_inherit_fake_defaults(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """Only endpoint+token must fail closed; never inherit Fake model/version/dims."""

    monkeypatch.setenv("RAG_ANCHOR_EMBEDDING_PROVIDER", mode)
    monkeypatch.setenv("RAG_ANCHOR_EMBEDDING_ENDPOINT", "https://example.invalid/emb")
    monkeypatch.setenv("RAG_ANCHOR_EMBEDDING_TOKEN", "secret-token")
    monkeypatch.delenv("RAG_ANCHOR_EMBEDDING_MODEL_KEY", raising=False)
    monkeypatch.delenv("RAG_ANCHOR_EMBEDDING_VERSION", raising=False)
    monkeypatch.delenv("RAG_ANCHOR_EMBEDDING_DIMENSIONS", raising=False)
    with pytest.raises(ProviderConfigError) as excinfo:
        get_settings()
    message = str(excinfo.value)
    assert "EMBEDDING_MODEL_KEY" in message
    assert "EMBEDDING_VERSION" in message
    assert "EMBEDDING_DIMENSIONS" in message


def test_http_json_answer_does_not_inherit_fake_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_PROVIDER", "http_json")
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_ENDPOINT", "https://example.invalid/ans")
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_TOKEN", "answer-secret")
    monkeypatch.delenv("RAG_ANCHOR_ANSWER_MODEL_KEY", raising=False)
    monkeypatch.delenv("RAG_ANCHOR_ANSWER_VERSION", raising=False)
    with pytest.raises(ProviderConfigError) as excinfo:
        get_settings()
    message = str(excinfo.value)
    assert "ANSWER_MODEL_KEY" in message
    assert "ANSWER_VERSION" in message


def test_programmatic_http_json_settings_do_not_inherit_fake_defaults() -> None:
    """Direct Settings(...) must fail closed like the env path; no Fake metadata."""

    with pytest.raises(ProviderConfigError) as excinfo:
        Settings(
            database_url="postgresql+psycopg://x",
            embedding_provider="http_json",
            embedding_endpoint="https://example.invalid/emb",
            embedding_token="secret-token",
        )
    message = str(excinfo.value)
    assert "EMBEDDING_MODEL_KEY" in message
    assert "EMBEDDING_VERSION" in message
    assert "EMBEDDING_DIMENSIONS" in message


def test_programmatic_http_json_answer_settings_do_not_inherit_fake_defaults() -> None:
    with pytest.raises(ProviderConfigError) as excinfo:
        Settings(
            database_url="postgresql+psycopg://x",
            answer_provider="http_json",
            answer_endpoint="https://example.invalid/ans",
            answer_token="answer-secret",
        )
    message = str(excinfo.value)
    assert "ANSWER_MODEL_KEY" in message
    assert "ANSWER_VERSION" in message


def test_programmatic_fake_settings_still_get_fake_metadata() -> None:
    settings = Settings(database_url="postgresql+psycopg://x")
    assert settings.embedding_provider == "fake"
    assert settings.embedding_model_key == "fake-hash-v1"
    assert settings.embedding_version == "fake-v1"
    assert settings.embedding_dimensions == 8
    assert settings.answer_model_key == "fake-answer"
    assert settings.answer_version == "fake-answer-v1"


def test_openai_answer_can_be_selected_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_PROVIDER", "openai")
    monkeypatch.setenv(
        "RAG_ANCHOR_ANSWER_ENDPOINT", "https://example.invalid/v1/responses"
    )
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_MODEL_KEY", "gpt-6-sol")
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_VERSION", "openai-responses-v1")
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_TOKEN", "")

    with pytest.raises(ProviderConfigError, match="ANSWER_TOKEN"):
        get_settings()

    monkeypatch.setenv("RAG_ANCHOR_ANSWER_TOKEN", "synthetic-key")
    settings = get_settings()
    generator = build_answer_generator(settings)
    assert isinstance(generator, OpenAIAnswerGenerator)
    try:
        assert generator.model_key == "gpt-6-sol"
        assert generator.generator_version == "openai-responses-v1"
    finally:
        generator.transport.close()


def test_openai_answer_requires_explicit_model_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_PROVIDER", "openai")
    monkeypatch.setenv(
        "RAG_ANCHOR_ANSWER_ENDPOINT", "https://example.invalid/v1/responses"
    )
    monkeypatch.setenv("RAG_ANCHOR_ANSWER_TOKEN", "synthetic-key")
    monkeypatch.delenv("RAG_ANCHOR_ANSWER_MODEL_KEY", raising=False)
    monkeypatch.delenv("RAG_ANCHOR_ANSWER_VERSION", raising=False)

    with pytest.raises(ProviderConfigError) as excinfo:
        get_settings()

    assert "RAG_ANCHOR_ANSWER_MODEL_KEY" in str(excinfo.value)
    assert "RAG_ANCHOR_ANSWER_VERSION" in str(excinfo.value)
