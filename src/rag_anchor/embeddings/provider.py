"""Embedding provider protocol and factory."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from rag_anchor.config import Settings
from rag_anchor.providers.identity import ModelEvidence


@dataclass(frozen=True, slots=True)
class ObservedEmbeddingBatch:
    vectors: list[list[float]]
    evidence: tuple[ModelEvidence | None, ...]


@runtime_checkable
class ObservedDocumentEmbedder(Protocol):
    def embed_documents_observed(
        self, texts: Sequence[str]
    ) -> ObservedEmbeddingBatch: ...


@runtime_checkable
class ObservedQueryBatchEmbedder(Protocol):
    def embed_queries_observed(
        self, texts: Sequence[str]
    ) -> ObservedEmbeddingBatch | None:
        """Return one query batch or None if the provider cannot batch it."""
        ...


@runtime_checkable
class ObservedQueryEmbedder(Protocol):
    def embed_query_observed(
        self, text: str
    ) -> tuple[list[float], ModelEvidence | None]: ...


class EmbeddingProviderError(RuntimeError):
    """Raised when an embedding provider fails or returns invalid vectors."""

    model_evidence: ModelEvidence | None = None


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

    Remote providers require explicit configuration.
    """

    mode = settings.embedding_provider
    if mode == "fake":
        from rag_anchor.embeddings.fake import FakeEmbeddingProvider

        return FakeEmbeddingProvider(
            dimensions=settings.embedding_dimensions,
            model_key=settings.embedding_model_key,
            embedding_version=settings.embedding_version,
        )
    if mode in ("http_json", "openai"):
        from rag_anchor.embeddings.remote import build_http_json_embedding_provider

        return build_http_json_embedding_provider(settings)
    raise EmbeddingProviderError(
        f"unsupported embedding provider {mode!r}. Use 'fake', 'http_json' or 'openai'."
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
