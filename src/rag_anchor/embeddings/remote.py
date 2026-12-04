"""http_json EmbeddingProvider adapter (normalized JSON protocol)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, cast
from uuid import uuid4

from rag_anchor.config import Settings, validate_http_json_embedding_settings
from rag_anchor.embeddings.provider import (
    EmbeddingProviderError,
    validate_embedding_batch,
)
from rag_anchor.providers.http_json import HttpJsonTransport, HttpJsonTransportError


@dataclass(slots=True)
class HttpJsonEmbeddingProvider:
    """Remote embedding adapter; local config is authoritative for metadata."""

    model_key: str
    dimensions: int
    embedding_version: str
    remote_batch_size: int
    transport: HttpJsonTransport

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        aggregated: list[list[float] | None] = [None] * len(texts)
        batch_size = max(1, self.remote_batch_size)
        for start in range(0, len(texts), batch_size):
            end = min(start + batch_size, len(texts))
            chunk = list(texts[start:end])
            vectors = self._embed_batch(chunk)
            for offset, vector in enumerate(vectors):
                aggregated[start + offset] = vector
        if any(item is None for item in aggregated):
            raise EmbeddingProviderError("remote embedding aggregation missing vectors")
        result = [item for item in aggregated if item is not None]
        validate_embedding_batch(
            result, expected_count=len(texts), dimensions=self.dimensions
        )
        return result

    def embed_query(self, text: str) -> list[float]:
        vectors = self._embed_batch([text])
        validate_embedding_batch(vectors, expected_count=1, dimensions=self.dimensions)
        return vectors[0]

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        payload = {
            "model": self.model_key,
            "inputs": texts,
            "trace_id": uuid4().hex,
        }
        try:
            body = self.transport.post_json(payload)
        except HttpJsonTransportError as exc:
            raise EmbeddingProviderError(
                f"remote embedding failed: {exc.error_type}"
            ) from exc
        return self._parse_response(body, expected_count=len(texts))

    def _parse_response(
        self, body: dict[str, Any], *, expected_count: int
    ) -> list[list[float]]:
        model = body.get("model")
        if model is not None:
            if not isinstance(model, str):
                raise EmbeddingProviderError(
                    "remote embedding model must be a string when present"
                )
            if model != self.model_key:
                raise EmbeddingProviderError(
                    "remote embedding model does not match configuration"
                )
        version = body.get("version")
        if version is None:
            version = self.embedding_version
        else:
            if not isinstance(version, str):
                raise EmbeddingProviderError(
                    "remote embedding version must be a string when present"
                )
            if version != self.embedding_version:
                raise EmbeddingProviderError(
                    "remote embedding version does not match configuration"
                )
        dimensions = body.get("dimensions")
        if dimensions is None:
            raise EmbeddingProviderError("remote embedding response missing dimensions")
        # Strict: JSON number integers only (reject bool/str/float coerce).
        if type(dimensions) is not int:
            raise EmbeddingProviderError(
                "remote embedding dimensions must be an integer"
            )
        if dimensions != self.dimensions:
            raise EmbeddingProviderError(
                "remote embedding dimensions do not match configuration"
            )
        data_raw = body.get("data")
        if not isinstance(data_raw, list):
            raise EmbeddingProviderError(
                "remote embedding response data must be a list"
            )
        data_list = cast(list[object], data_raw)
        if len(data_list) != expected_count:
            raise EmbeddingProviderError("remote embedding response count mismatch")
        seen: set[int] = set()
        ordered: list[list[float] | None] = [None] * expected_count
        for entry in data_list:
            if not isinstance(entry, dict):
                raise EmbeddingProviderError(
                    "remote embedding data entries must be objects"
                )
            item = cast(dict[str, object], entry)
            if "index" not in item or "embedding" not in item:
                raise EmbeddingProviderError(
                    "remote embedding data entries require index and embedding"
                )
            index_raw = item["index"]
            if type(index_raw) is not int:
                raise EmbeddingProviderError(
                    "remote embedding index must be an integer"
                )
            index = index_raw
            if index < 0 or index >= expected_count or index in seen:
                raise EmbeddingProviderError(
                    "remote embedding response index is invalid or duplicated"
                )
            seen.add(index)
            embedding_raw = item["embedding"]
            if not isinstance(embedding_raw, list) or not embedding_raw:
                raise EmbeddingProviderError(
                    "remote embedding vector must be a non-empty list"
                )
            embedding_list = cast(list[object], embedding_raw)
            vector: list[float] = []
            for value in embedding_list:
                # Accept JSON numbers only; reject str/bool silent coerce.
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise EmbeddingProviderError(
                        "remote embedding vector values must be numbers"
                    )
                vector.append(float(value))
            if len(vector) != self.dimensions:
                raise EmbeddingProviderError(
                    "remote embedding vector dimension mismatch"
                )
            ordered[index] = vector
        if len(seen) != expected_count or any(item is None for item in ordered):
            raise EmbeddingProviderError(
                "remote embedding response indexes are incomplete"
            )
        return [item for item in ordered if item is not None]


def build_http_json_embedding_provider(
    settings: Settings,
    *,
    transport: HttpJsonTransport | None = None,
) -> HttpJsonEmbeddingProvider:
    """Construct a configured http_json embedding provider (fail closed)."""

    validate_http_json_embedding_settings(settings)
    assert settings.embedding_endpoint is not None
    assert settings.embedding_token is not None
    resolved = transport or HttpJsonTransport(
        endpoint=settings.embedding_endpoint,
        token=settings.embedding_token,
        connect_timeout_seconds=settings.embedding_connect_timeout_seconds,
        read_timeout_seconds=settings.embedding_read_timeout_seconds,
        total_timeout_seconds=settings.embedding_total_timeout_seconds,
        max_retries=settings.embedding_max_retries,
        role="embedding",
    )
    return HttpJsonEmbeddingProvider(
        model_key=settings.embedding_model_key,
        dimensions=settings.embedding_dimensions,
        embedding_version=settings.embedding_version,
        remote_batch_size=settings.embedding_remote_batch_size,
        transport=resolved,
    )
