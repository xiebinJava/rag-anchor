"""Embedding providers and knowledge-base indexing."""

from rag_anchor.embeddings.fake import FakeEmbeddingProvider
from rag_anchor.embeddings.indexing import DefaultIndexingService
from rag_anchor.embeddings.models import IndexResult
from rag_anchor.embeddings.provider import (
    EmbeddingProvider,
    EmbeddingProviderError,
    build_embedding_provider,
)

__all__ = [
    "DefaultIndexingService",
    "EmbeddingProvider",
    "EmbeddingProviderError",
    "FakeEmbeddingProvider",
    "IndexResult",
    "build_embedding_provider",
]
