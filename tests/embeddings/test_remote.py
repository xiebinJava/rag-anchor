"""Contract tests for HttpJsonEmbeddingProvider (MockTransport only)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from rag_anchor.config import Settings, get_settings
from rag_anchor.embeddings.provider import (
    EmbeddingProviderError,
    build_embedding_provider,
)
from rag_anchor.embeddings.remote import (
    HttpJsonEmbeddingProvider,
    build_http_json_embedding_provider,
)
from rag_anchor.providers.http_json import HttpJsonTransport
from rag_anchor.providers.identity import provider_evidence


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "database_url": "postgresql+psycopg://unused",
        "embedding_provider": "http_json",
        "embedding_endpoint": "https://example.invalid/emb",
        "embedding_token": "emb-secret",
        "embedding_model_key": "remote-emb",
        "embedding_version": "remote-v1",
        "embedding_dimensions": 3,
        "embedding_remote_batch_size": 32,
        "embedding_max_retries": 2,
    }
    base.update(overrides)
    return Settings(**base)


def _provider(handler: Any, *, batch_size: int = 32) -> HttpJsonEmbeddingProvider:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    transport = HttpJsonTransport(
        endpoint="https://example.invalid/emb",
        token="emb-secret",
        connect_timeout_seconds=5.0,
        read_timeout_seconds=30.0,
        total_timeout_seconds=35.0,
        max_retries=0,
        role="embedding",
        client=client,
    )
    return HttpJsonEmbeddingProvider(
        model_key="remote-emb",
        dimensions=3,
        embedding_version="remote-v1",
        remote_batch_size=batch_size,
        transport=transport,
    )


def test_openai_provider_embeds_documents_and_queries_with_3072_dimensions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint = "https://example.invalid/v1/embeddings"
    model = "text-embedding-3-large"
    token = "fixture-embedding-access"
    for key, value in {
        "RAG_ANCHOR_EMBEDDING_PROVIDER": "openai",
        "RAG_ANCHOR_EMBEDDING_ENDPOINT": endpoint,
        "RAG_ANCHOR_EMBEDDING_TOKEN": token,
        "RAG_ANCHOR_EMBEDDING_MODEL_KEY": model,
        "RAG_ANCHOR_EMBEDDING_VERSION": "openai-3072-v1",
        "RAG_ANCHOR_EMBEDDING_DIMENSIONS": "3072",
        "RAG_ANCHOR_EMBEDDING_REMOTE_BATCH_SIZE": "2",
    }.items():
        monkeypatch.setenv(key, value)

    vectors = {
        "采购流程": [0.125] * 3072,
        "保修条款": [0.25] * 3072,
        "预算调整": [0.5] * 3072,
        "采购要找谁审批？": [0.375] * 3072,
    }
    batches: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == endpoint
        assert request.headers["Authorization"] == f"Bearer {token}"
        payload = json.loads(request.content)
        inputs = payload["input"]
        assert payload == {
            "model": model,
            "input": inputs,
            "dimensions": 3072,
            "encoding_format": "float",
        }
        batches.append(inputs)
        return httpx.Response(
            200,
            json={
                "object": "list",
                "model": model,
                "data": [
                    {"object": "embedding", "index": i, "embedding": vectors[inputs[i]]}
                    for i in reversed(range(len(inputs)))
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:

        def test_client(**_kwargs: Any) -> httpx.Client:
            return client

        monkeypatch.setattr(httpx, "Client", test_client)
        provider = build_embedding_provider(get_settings())
        assert provider.embed_documents(["采购流程", "保修条款", "预算调整"]) == [
            vectors["采购流程"],
            vectors["保修条款"],
            vectors["预算调整"],
        ]
        assert provider.embed_query("采购要找谁审批？") == vectors["采购要找谁审批？"]
        assert provider.dimensions == 3072
        assert provider.embedding_version == "openai-3072-v1"
    assert batches == [["采购流程", "保修条款"], ["预算调整"], ["采购要找谁审批？"]]


def test_embed_documents_request_and_order() -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        captured.append(body)
        assert body["model"] == "remote-emb"
        assert "trace_id" in body
        data = [
            {"index": 1, "embedding": [0.4, 0.5, 0.6]},
            {"index": 0, "embedding": [0.1, 0.2, 0.3]},
        ]
        return httpx.Response(
            200,
            json={
                "model": "remote-emb",
                "version": "remote-v1",
                "dimensions": 3,
                "data": data,
            },
        )

    provider = _provider(handler)
    vectors = provider.embed_documents(["a", "b"])
    assert vectors == [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]
    assert captured[0]["inputs"] == ["a", "b"]


@pytest.mark.parametrize(
    ("response_model", "vector_length", "error"),
    [
        ("text-embedding-3-small", 3072, "model does not match"),
        ("text-embedding-3-large", 1536, "vector dimension mismatch"),
    ],
)
def test_openai_rejects_vectors_for_a_different_model_or_dimension(
    response_model: str, vector_length: int, error: str
) -> None:
    settings = _settings(
        embedding_provider="openai",
        embedding_model_key="text-embedding-3-large",
        embedding_dimensions=3072,
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": response_model,
                "data": [{"index": 0, "embedding": [0.125] * vector_length}],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = build_http_json_embedding_provider(
            settings,
            transport=HttpJsonTransport(
                endpoint="https://example.invalid/emb",
                token="fixture-embedding-access",
                connect_timeout_seconds=5.0,
                read_timeout_seconds=30.0,
                total_timeout_seconds=35.0,
                max_retries=0,
                role="embedding",
                client=client,
            ),
        )
        with pytest.raises(EmbeddingProviderError, match=error):
            provider.embed_query("采购审批")


def test_embed_query() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        assert body["inputs"] == ["q"]
        return httpx.Response(
            200,
            json={
                "model": "remote-emb",
                "version": "remote-v1",
                "dimensions": 3,
                "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}],
            },
        )

    provider = _provider(handler)
    assert provider.embed_query("q") == [0.1, 0.2, 0.3]


def test_model_mismatch_rejected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={
                "model": "other",
                "version": "remote-v1",
                "dimensions": 3,
                "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}],
            },
        )

    provider = _provider(handler)
    with pytest.raises(EmbeddingProviderError, match="model"):
        provider.embed_query("q")


def test_dimension_mismatch_rejected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={
                "model": "remote-emb",
                "version": "remote-v1",
                "dimensions": 2,
                "data": [{"index": 0, "embedding": [0.1, 0.2]}],
            },
        )

    provider = _provider(handler)
    with pytest.raises(EmbeddingProviderError, match="dimensions"):
        provider.embed_query("q")


def test_split_batch_preserves_order_and_aborts_on_failure() -> None:
    calls: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        calls.append(list(body["inputs"]))
        if len(calls) == 2:
            return httpx.Response(500, json={"error": "boom"})
        data = [
            {"index": i, "embedding": [float(i), 0.0, 0.0]}
            for i in range(len(body["inputs"]))
        ]
        return httpx.Response(
            200,
            json={
                "model": "remote-emb",
                "version": "remote-v1",
                "dimensions": 3,
                "data": data,
            },
        )

    provider = _provider(handler, batch_size=2)
    texts = ["t0", "t1", "t2", "t3", "t4"]
    with pytest.raises(EmbeddingProviderError):
        provider.embed_documents(texts)
    assert calls == [["t0", "t1"], ["t2", "t3"]]


def test_split_batch_success_order() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        data = [
            {"index": i, "embedding": [float(i + 1), 0.0, 0.0]}
            for i in range(len(body["inputs"]))
        ]
        return httpx.Response(
            200,
            json={
                "model": "remote-emb",
                "version": "remote-v1",
                "dimensions": 3,
                "data": data,
            },
        )

    provider = _provider(handler, batch_size=2)
    vectors = provider.embed_documents(["a", "b", "c"])
    assert len(vectors) == 3
    # First sub-batch indexes 0,1 -> 1.0, 2.0; second sub-batch index 0 -> 1.0
    assert vectors[0][0] == 1.0
    assert vectors[1][0] == 2.0
    assert vectors[2][0] == 1.0


def test_factory_builds_http_json() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={
                "model": "remote-emb",
                "version": "remote-v1",
                "dimensions": 3,
                "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}],
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    transport = HttpJsonTransport(
        endpoint="https://example.invalid/emb",
        token="emb-secret",
        connect_timeout_seconds=5.0,
        read_timeout_seconds=30.0,
        total_timeout_seconds=35.0,
        max_retries=0,
        role="embedding",
        client=client,
    )
    provider = build_http_json_embedding_provider(_settings(), transport=transport)
    assert provider.embed_query("q") == [0.1, 0.2, 0.3]


def test_assert_provider_matches_index_model_only_for_empty() -> None:
    from rag_anchor.embeddings.fake import FakeEmbeddingProvider
    from rag_anchor.embeddings.provider import (
        ProviderIndexIncompatibleError,
        assert_provider_matches_index,
    )

    provider = FakeEmbeddingProvider(
        dimensions=8, model_key="a", embedding_version="v1"
    )
    assert_provider_matches_index(
        provider=provider,
        index_model_key="a",
        index_embedding_version="v1",
        index_dimensions=None,
    )
    with pytest.raises(ProviderIndexIncompatibleError):
        assert_provider_matches_index(
            provider=provider,
            index_model_key="b",
            index_embedding_version="v1",
            index_dimensions=None,
        )


@pytest.mark.parametrize(
    "body",
    [
        {
            "model": "remote-emb",
            "version": "remote-v1",
            "dimensions": "3",
            "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}],
        },
        {
            "model": "remote-emb",
            "version": "remote-v1",
            "dimensions": 3,
            "data": [{"index": "0", "embedding": [0.1, 0.2, 0.3]}],
        },
        {
            "model": "remote-emb",
            "version": "remote-v1",
            "dimensions": 3,
            "data": [{"index": 0, "embedding": ["0.1", 0.2, 0.3]}],
        },
        {
            "model": "remote-emb",
            "version": "remote-v1",
            "dimensions": 3.0,
            "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}],
        },
    ],
)
def test_embedding_rejects_silent_type_coercion(body: dict[str, Any]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json=body)

    provider = _provider(handler)
    with pytest.raises(EmbeddingProviderError):
        provider.embed_query("q")


def test_incompatible_embedding_response_retains_observed_deployment() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "remote-emb",
                "version": "remote-v2",
                "model_snapshot": "deployment-b",
                "dimensions": 3,
                "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}],
            },
        )

    provider = _provider(handler)
    with pytest.raises(EmbeddingProviderError, match="version does not match") as error:
        provider.embed_query("What is the retention period?")

    assert error.value.model_evidence is not None
    assert error.value.model_evidence == provider_evidence(
        "http_json",
        "deployment-b",
        model="remote-emb",
        endpoint="https://example.invalid/emb",
    )
