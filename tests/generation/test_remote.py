"""Contract tests for HttpJsonAnswerGenerator (MockTransport only)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from rag_anchor.config import Settings
from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer
from rag_anchor.generation.provider import AnswerProviderError, build_answer_generator
from rag_anchor.generation.remote import (
    HttpJsonAnswerGenerator,
    build_http_json_answer_generator,
)
from rag_anchor.providers.http_json import HttpJsonTransport
from rag_anchor.providers.identity import provider_evidence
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


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "database_url": "postgresql+psycopg://unused",
        "answer_provider": "http_json",
        "answer_endpoint": "https://example.invalid/answer",
        "answer_token": "ans-secret",
        "answer_model_key": "remote-ans",
        "answer_version": "remote-ans-v1",
    }
    base.update(overrides)
    return Settings(**base)


def _generator(handler: Any, *, max_retries: int = 0) -> HttpJsonAnswerGenerator:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    transport = HttpJsonTransport(
        endpoint="https://example.invalid/answer",
        token="ans-secret",
        connect_timeout_seconds=5.0,
        read_timeout_seconds=30.0,
        total_timeout_seconds=35.0,
        max_retries=max_retries,
        role="answer",
        client=client,
    )
    return HttpJsonAnswerGenerator(
        model_key="remote-ans",
        generator_version="remote-ans-v1",
        transport=transport,
    )


def test_answer_request_shape_and_mapping() -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        captured.append(body)
        assert body["model"] == "remote-ans"
        assert body["question"] == "q"
        assert body["citation_candidates"] == ["a", "b"]
        assert body["no_answer_policy"] == "return_no_answer"
        assert "trace_id" in body
        assert len(body["evidence"]) == 2
        assert body["evidence"][0]["chunk_id"] == "a"
        return httpx.Response(
            200,
            json={
                "model": "remote-ans",
                "version": "remote-ans-v1",
                "answer": "grounded",
                "citation_chunk_ids": ["a"],
                "no_answer": False,
            },
        )

    generated = _generator(handler).generate(
        AnswerRequest(question="q", evidence=_evidence("a", "b"), max_tokens=128)
    )
    assert captured[0]["max_tokens"] == 128
    assert generated == GeneratedAnswer(
        answer="grounded",
        citation_chunk_ids=("a",),
        no_answer=False,
        generator_version="remote-ans-v1",
    )


def test_no_answer_invariants() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={
                "model": "remote-ans",
                "version": "remote-ans-v1",
                "answer": None,
                "citation_chunk_ids": [],
                "no_answer": True,
            },
        )

    generated = _generator(handler).generate(
        AnswerRequest(question="q", evidence=_evidence("a"))
    )
    assert generated.no_answer is True
    assert generated.answer is None
    assert generated.citation_chunk_ids == ()


@pytest.mark.parametrize(
    "body",
    [
        {"no_answer": True, "answer": "x", "citation_chunk_ids": []},
        {"no_answer": True, "answer": None, "citation_chunk_ids": ["a"]},
        {"no_answer": False, "answer": "", "citation_chunk_ids": ["a"]},
        {"no_answer": False, "answer": "ok", "citation_chunk_ids": []},
        {"no_answer": False, "answer": "ok", "citation_chunk_ids": ["missing"]},
        {"answer": "ok", "citation_chunk_ids": ["a"]},
        {"no_answer": True, "citation_chunk_ids": []},  # answer key missing
    ],
)
def test_malformed_or_illegal_response(body: dict[str, Any]) -> None:
    payload = {
        "model": "remote-ans",
        "version": "remote-ans-v1",
        **body,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json=payload)

    with pytest.raises(AnswerProviderError):
        _generator(handler).generate(
            AnswerRequest(question="q", evidence=_evidence("a"))
        )


def test_model_version_mismatch() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={
                "model": "other",
                "version": "remote-ans-v1",
                "answer": "x",
                "citation_chunk_ids": ["a"],
                "no_answer": False,
            },
        )

    with pytest.raises(AnswerProviderError, match="model"):
        _generator(handler).generate(
            AnswerRequest(question="q", evidence=_evidence("a"))
        )


def test_answer_does_not_retry_on_429() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        calls["n"] += 1
        return httpx.Response(429, json={"error": "rate"})

    # Explicit max_retries=2 would bill duplicates; M3.1 Answer must stay 0.
    with pytest.raises(AnswerProviderError):
        _generator(handler, max_retries=0).generate(
            AnswerRequest(question="q", evidence=_evidence("a"))
        )
    assert calls["n"] == 1


def test_factory_defaults_fake_and_builds_http_json() -> None:
    fake = build_answer_generator(
        Settings(database_url="postgresql+psycopg://unused", answer_provider="fake")
    )
    assert fake.model_key == "fake-answer"

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={
                "model": "remote-ans",
                "version": "remote-ans-v1",
                "answer": "ok",
                "citation_chunk_ids": ["a"],
                "no_answer": False,
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    transport = HttpJsonTransport(
        endpoint="https://example.invalid/answer",
        token="ans-secret",
        connect_timeout_seconds=5.0,
        read_timeout_seconds=30.0,
        total_timeout_seconds=35.0,
        max_retries=0,
        role="answer",
        client=client,
    )
    remote = build_http_json_answer_generator(_settings(), transport=transport)
    out = remote.generate(AnswerRequest(question="q", evidence=_evidence("a")))
    assert out.answer == "ok"


def test_fake_exposes_model_key() -> None:
    from rag_anchor.generation.fake import FakeAnswerGenerator

    assert FakeAnswerGenerator().model_key == "fake-answer"


@pytest.mark.parametrize(
    "body",
    [
        {
            "no_answer": "false",
            "answer": "ok",
            "citation_chunk_ids": ["a"],
        },
        {
            "no_answer": False,
            "answer": "ok",
            "citation_chunk_ids": [1],
        },
        {
            "no_answer": 0,
            "answer": "ok",
            "citation_chunk_ids": ["a"],
        },
    ],
)
def test_answer_rejects_silent_type_coercion(body: dict[str, Any]) -> None:
    payload = {
        "model": "remote-ans",
        "version": "remote-ans-v1",
        **body,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json=payload)

    with pytest.raises(AnswerProviderError):
        _generator(handler).generate(
            AnswerRequest(question="q", evidence=_evidence("a"))
        )


def test_answer_generator_forces_zero_retries_without_mutating_shared_transport() -> (
    None
):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        calls["n"] += 1
        return httpx.Response(429, json={"error": "rate"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    transport = HttpJsonTransport(
        endpoint="https://example.invalid/answer",
        token="ans-secret",
        connect_timeout_seconds=5.0,
        read_timeout_seconds=30.0,
        total_timeout_seconds=35.0,
        max_retries=3,
        role="embedding",  # sneaky: non-answer role with retries
        client=client,
    )
    # Direct construct must still force zero retries for Answer path,
    # without mutating a Transport that Embedding may share.
    generator = HttpJsonAnswerGenerator(
        model_key="remote-ans",
        generator_version="remote-ans-v1",
        transport=transport,
    )
    assert transport.max_retries == 3
    assert generator.transport is not transport
    assert generator.transport.max_retries == 0
    with pytest.raises(AnswerProviderError):
        generator.generate(AnswerRequest(question="q", evidence=_evidence("a")))
    assert calls["n"] == 1


def test_missing_answer_key_is_provider_error_not_no_answer() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={
                "model": "remote-ans",
                "version": "remote-ans-v1",
                "no_answer": True,
                "citation_chunk_ids": [],
            },
        )

    with pytest.raises(AnswerProviderError, match="missing answer"):
        _generator(handler).generate(
            AnswerRequest(question="q", evidence=_evidence("a"))
        )


def test_incompatible_answer_response_retains_observed_deployment() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "remote-ans",
                "version": "remote-ans-v2",
                "model_snapshot": "deployment-b",
                "answer": "grounded",
                "citation_chunk_ids": ["a"],
                "no_answer": False,
            },
        )

    generator = _generator(handler)
    with pytest.raises(AnswerProviderError, match="version does not match") as error:
        generator.generate(AnswerRequest(question="q", evidence=_evidence("a")))

    assert error.value.reason == "generation_failed"
    assert error.value.model_evidence is not None
    assert error.value.model_evidence == provider_evidence(
        "http_json",
        "deployment-b",
        model="remote-ans",
        endpoint="https://example.invalid/answer",
    )
