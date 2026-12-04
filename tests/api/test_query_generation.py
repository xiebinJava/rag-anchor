"""HTTP mapping for grounded answers, citations, and provider errors."""

from __future__ import annotations

from typing import Any, Protocol, cast

import pytest
from fastapi.testclient import TestClient

from rag_anchor.app import build_fixture_query_service, create_app
from rag_anchor.generation.fake import FakeAnswerGenerator
from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer
from rag_anchor.generation.provider import AnswerProviderError
from rag_anchor.rag.models import QueryResult
from rag_anchor.rag.query import QueryService
from rag_anchor.rag.source import default_fixture_source


class ResponseLike(Protocol):
    status_code: int

    def json(self) -> Any: ...


class ClientLike(Protocol):
    def post(self, url: str, json: dict[str, Any]) -> ResponseLike: ...


class _FailingAnswerGenerator:
    model_key = "test-answer"
    generator_version = "test-v1"

    def __init__(self, reason: str) -> None:
        self.reason = reason

    def generate(self, request: AnswerRequest) -> GeneratedAnswer:
        del request
        raise AnswerProviderError("private source excerpt", reason=self.reason)


class _BadCitationGenerator:
    model_key = "test-answer"
    generator_version = "test-v1"

    def generate(self, request: AnswerRequest) -> GeneratedAnswer:
        return GeneratedAnswer(
            answer="fabricated",
            citation_chunk_ids=("not-in-evidence",),
            no_answer=False,
            generator_version="bad",
        )


def test_query_citations_are_validated_cited_set_only() -> None:
    client = cast(ClientLike, TestClient(create_app(build_fixture_query_service())))

    response = client.post(
        "/api/v1/query",
        json={"question": "Which database does RAGAnchor use?", "top_k": 3},
    )

    assert response.status_code == 200
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] == 10000
    data = payload["data"]
    assert data["no_answer"] is False
    assert data["answer"]
    assert len(data["citations"]) >= 1
    # Fake generator cites only the supporting chunk, not every retrieved candidate.
    for citation in data["citations"]:
        assert citation["chunk_id"]
        assert citation["document_id"] == "rag-anchor-baseline"


@pytest.mark.parametrize(
    ("reason", "stage", "diagnostic"),
    [
        ("answer_timeout", "transport", "answer_timeout"),
        ("response_incomplete", "provider_response", "response_incomplete"),
        ("provider_refusal", "provider_response", "provider_refusal"),
        ("invalid_citation", "validation", "invalid_citation"),
        ("private token", "generation", "generation_failed"),
    ],
)
def test_query_provider_failure_maps_to_stable_error_not_no_answer(
    caplog: pytest.LogCaptureFixture, reason: str, stage: str, diagnostic: str
) -> None:
    source = default_fixture_source()
    # Reuse real retrieval so evidence is non-empty, then fail at generation.
    service = QueryService(source, answer_generator=_FailingAnswerGenerator(reason))
    client = cast(ClientLike, TestClient(create_app(service)))

    response = client.post(
        "/api/v1/query",
        json={"question": "Which database does RAGAnchor use?"},
    )

    assert response.status_code == 502
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] == 50202
    assert payload["msg"] == "answer_provider_error"
    assert payload["trace_id"]
    assert payload["data"] is None
    record = next(r for r in caplog.records if r.name == "rag_anchor.api.errors")
    assert record.__dict__["answer_error_stage"] == stage
    assert record.__dict__["answer_error_reason"] == diagnostic
    assert payload["trace_id"] in record.getMessage()
    assert "private source excerpt" not in str(record.__dict__)
    assert "private token" not in str(record.__dict__)


def test_query_citation_validation_failure_maps_to_stable_error() -> None:
    service = QueryService(
        default_fixture_source(),
        answer_generator=_BadCitationGenerator(),
    )
    client = cast(ClientLike, TestClient(create_app(service)))

    response = client.post(
        "/api/v1/query",
        json={"question": "Which database does RAGAnchor use?"},
    )

    assert response.status_code == 500
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] == 50001
    assert payload["msg"] == "citation_validation_error"
    assert payload["data"] is None


def test_query_service_exposes_cited_chunks_separately_from_evidence() -> None:
    service = QueryService(default_fixture_source())
    result = service.query("Which database does RAGAnchor use?", top_k=3)

    assert isinstance(result, QueryResult)
    assert result.no_answer is False
    assert len(result.evidence) >= 1
    assert len(result.cited_chunks) >= 1
    assert len(result.cited_chunks) <= len(result.evidence)
    cited_ids = {item.chunk.chunk_id for item in result.cited_chunks}
    evidence_ids = {item.chunk.chunk_id for item in result.evidence}
    assert cited_ids <= evidence_ids


def test_query_public_payload_omits_generator_model_key() -> None:
    source = default_fixture_source()
    service = QueryService(source, answer_generator=FakeAnswerGenerator())
    result = service.query("Which database does RAGAnchor use?", top_k=3)
    assert result.generator_model_key == "fake-answer"
    assert result.generator_version

    client = cast(ClientLike, TestClient(create_app(service)))
    response = client.post(
        "/api/v1/query",
        json={"question": "Which database does RAGAnchor use?"},
    )
    assert response.status_code == 200
    data = cast(dict[str, Any], response.json())["data"]
    assert "generator_model_key" not in data
    assert "generator_version" not in data
