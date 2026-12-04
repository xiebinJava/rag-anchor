"""Embedding provider protocol and factory."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from rag_anchor.config import Settings


class EmbeddingProviderError(RuntimeError):
    """Raised when an embedding provider fails or returns invalid vectors."""


class ProviderIndexIncompatibleError(EmbeddingProviderError):
    """Configured embedding provider does not match the active index metadata."""


class EmbeddingProvider(Protocol):
    """Convert text into fixed-dimension embedding vectors."""

    model_key: str
    dimensions: int
    embedding_version: str

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


def build_embedding_provider(settings: Settings) -> EmbeddingProvider:
    """Construct the configured embedding provider.

    Fake remains the default. ``http_json`` is opt-in and fail-closed.
    """

    mode = settings.embedding_provider
    if mode == "fake":
        from rag_anchor.embeddings.fake import FakeEmbeddingProvider

        return FakeEmbeddingProvider(
            dimensions=settings.embedding_dimensions,
            model_key=settings.embedding_model_key,
            embedding_version=settings.embedding_version,
        )
    if mode == "http_json":
        from rag_anchor.embeddings.remote import build_http_json_embedding_provider

        return build_http_json_embedding_provider(settings)
    raise EmbeddingProviderError(
        f"unsupported embedding provider {mode!r}; use 'fake' or 'http_json'"
    )


def validate_embedding_batch(
    vectors: Sequence[Sequence[float]],
    *,
    expected_count: int,
    dimensions: int,
) -> None:
    """Validate provider output length and per-vector dimensions."""

    if len(vectors) != expected_count:
        raise EmbeddingProviderError(
            f"embedding batch size mismatch: expected {expected_count}, "
            f"got {len(vectors)}"
        )
    for index, vector in enumerate(vectors):
        if len(vector) != dimensions:
            raise EmbeddingProviderError(
                f"embedding dimension mismatch at index {index}: "
                f"expected {dimensions}, got {len(vector)}"
            )


def assert_provider_matches_index(
    *,
    provider: EmbeddingProvider,
    index_model_key: str,
    index_embedding_version: str,
    index_dimensions: int | None,
    query_vector_length: int | None = None,
) -> None:
    """Validate provider vs IndexVersion model/version and dimension sources.

    ``IndexVersion`` has no dimensions column. When ``index_dimensions`` is
    provided (from existing ChunkEmbedding rows), it must match the provider.
    Empty active indexes only require model/version agreement. Query vector
    length is checked when supplied.
    """

    if provider.model_key != index_model_key:
        raise ProviderIndexIncompatibleError(
            "embedding provider model_key does not match active index"
        )
    if provider.embedding_version != index_embedding_version:
        raise ProviderIndexIncompatibleError(
            "embedding provider embedding_version does not match active index"
        )
    if index_dimensions is not None and provider.dimensions != index_dimensions:
        raise ProviderIndexIncompatibleError(
            "embedding provider dimensions do not match active index embeddings"
        )
    if query_vector_length is not None and query_vector_length != provider.dimensions:
        raise ProviderIndexIncompatibleError(
            "query embedding length does not match provider dimensions"
        )
