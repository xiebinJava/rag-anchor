"""Normalized HTTP answer gateway and shared remote answer validation."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, cast
from uuid import uuid4

from rag_anchor.config import Settings, validate_http_json_answer_settings
from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer
from rag_anchor.generation.provider import AnswerProviderError
from rag_anchor.providers.http_json import HttpJsonTransport, HttpJsonTransportError
from rag_anchor.providers.identity import provider_evidence


@dataclass(slots=True)
class HttpJsonAnswerGenerator:
    """Remote answer adapter; Answer automatic retries remain disabled in M3.1."""

    model_key: str
    generator_version: str
    transport: HttpJsonTransport
    no_answer_policy: str = "return_no_answer"

    def __post_init__(self) -> None:
        self.transport = _without_answer_retries(self.transport)

    def generate(self, request: AnswerRequest) -> GeneratedAnswer:
        citation_candidates = [item.chunk.chunk_id for item in request.evidence]
        evidence_payload = [
            {
                "chunk_id": item.chunk.chunk_id,
                "document_id": item.chunk.document_id,
                "text": item.chunk.text,
                "source_url": item.chunk.source_url,
            }
            for item in request.evidence
        ]
        payload: dict[str, Any] = {
            "model": self.model_key,
            "question": request.question,
            "evidence": evidence_payload,
            "citation_candidates": citation_candidates,
            "no_answer_policy": self.no_answer_policy,
            "trace_id": uuid4().hex,
        }
        if request.max_tokens is not None:
            payload["max_tokens"] = request.max_tokens
        try:
            body = self.transport.post_json(payload)
        except HttpJsonTransportError as exc:
            raise AnswerProviderError(
                f"remote answer failed: {exc.error_type}",
                reason="answer_" + exc.error_type,
            ) from exc
        return self._parse_response(body, allowed_ids=set(citation_candidates))

    def _parse_response(
        self, body: dict[str, Any], *, allowed_ids: set[str]
    ) -> GeneratedAnswer:
        evidence = provider_evidence(
            "http_json",
            body.get("model_snapshot"),
            model=self.model_key,
            endpoint=self.transport.endpoint,
        )
        try:
            model = body.get("model")
            if model is not None:
                if not isinstance(model, str):
                    raise AnswerProviderError(
                        "remote answer model must be a string when present"
                    )
                if model != self.model_key:
                    raise AnswerProviderError(
                        "remote answer model does not match configuration"
                    )
            version = body.get("version")
            if version is None:
                version = self.generator_version
            else:
                if not isinstance(version, str):
                    raise AnswerProviderError(
                        "remote answer version must be a string when present"
                    )
                if version != self.generator_version:
                    raise AnswerProviderError(
                        "remote answer version does not match configuration"
                    )
            result = parse_structured_answer(
                body, allowed_ids=allowed_ids, version=version
            )
        except AnswerProviderError as exc:
            exc.model_evidence = evidence
            raise
        return replace(result, model_evidence=evidence)


def parse_structured_answer(
    body: dict[str, Any], *, allowed_ids: set[str], version: str
) -> GeneratedAnswer:
    """Validate the answer shape and resolve citations against candidate IDs."""

    if "no_answer" not in body:
        raise AnswerProviderError(
            "remote answer missing no_answer", reason="invalid_answer"
        )
    no_answer_raw = body["no_answer"]
    if type(no_answer_raw) is not bool:
        raise AnswerProviderError(
            "remote answer no_answer must be a boolean", reason="invalid_answer"
        )
    no_answer = no_answer_raw
    if "answer" not in body:
        raise AnswerProviderError(
            "remote answer missing answer", reason="invalid_answer"
        )
    answer = body["answer"]
    citations_raw = body.get("citation_chunk_ids")
    if citations_raw is None:
        raise AnswerProviderError(
            "remote answer missing citation_chunk_ids", reason="invalid_citation"
        )
    if not isinstance(citations_raw, list):
        raise AnswerProviderError(
            "citation_chunk_ids must be a list", reason="invalid_citation"
        )
    citation_items = cast(list[object], citations_raw)
    citations_list: list[str] = []
    for item in citation_items:
        if not isinstance(item, str):
            raise AnswerProviderError(
                "citation_chunk_ids entries must be strings", reason="invalid_citation"
            )
        citations_list.append(item)
    citations = tuple(citations_list)
    for chunk_id in citations:
        if chunk_id not in allowed_ids:
            raise AnswerProviderError(
                "remote answer citation_chunk_ids contains unknown id",
                reason="invalid_citation",
            )
    if no_answer:
        if answer not in (None, ""):
            raise AnswerProviderError(
                "no_answer=true requires empty answer", reason="invalid_answer"
            )
        if citations:
            raise AnswerProviderError(
                "no_answer=true requires empty citation_chunk_ids",
                reason="invalid_citation",
            )
        return GeneratedAnswer(
            answer=None,
            citation_chunk_ids=(),
            no_answer=True,
            generator_version=version,
        )
    if not isinstance(answer, str) or not answer.strip():
        raise AnswerProviderError(
            "no_answer=false requires non-empty answer text", reason="invalid_answer"
        )
    if not citations:
        raise AnswerProviderError(
            "no_answer=false requires at least one citation", reason="invalid_citation"
        )
    return GeneratedAnswer(
        answer=answer,
        citation_chunk_ids=citations,
        no_answer=False,
        generator_version=version,
    )


def _without_answer_retries(transport: HttpJsonTransport) -> HttpJsonTransport:
    if transport.max_retries == 0:
        return transport
    return replace(transport, max_retries=0, _owns_client=False)


def build_answer_transport(
    settings: Settings, *, transport: HttpJsonTransport | None = None
) -> HttpJsonTransport:
    """Use the configured HTTP transport with one attempt per answer."""

    validate_http_json_answer_settings(settings)
    if transport is not None:
        return _without_answer_retries(transport)
    assert settings.answer_endpoint is not None
    assert settings.answer_token is not None
    return HttpJsonTransport(
        endpoint=settings.answer_endpoint,
        token=settings.answer_token,
        connect_timeout_seconds=settings.answer_connect_timeout_seconds,
        read_timeout_seconds=settings.answer_read_timeout_seconds,
        total_timeout_seconds=settings.answer_total_timeout_seconds,
        max_retries=0,
        role="answer",
    )


def build_http_json_answer_generator(
    settings: Settings,
    *,
    transport: HttpJsonTransport | None = None,
) -> HttpJsonAnswerGenerator:
    """Construct a configured http_json answer generator (fail closed)."""

    return HttpJsonAnswerGenerator(
        model_key=settings.answer_model_key,
        generator_version=settings.answer_version,
        transport=build_answer_transport(settings, transport=transport),
    )
