"""Contract tests for the Fake Embedding Provider (no network / no keys)."""

from __future__ import annotations

import pytest

from rag_anchor.embeddings.fake import FakeEmbeddingProvider
from rag_anchor.embeddings.provider import (
    EmbeddingProviderError,
    validate_embedding_batch,
)


def test_fake_provider_is_deterministic() -> None:
    provider = FakeEmbeddingProvider(dimensions=8)
    first = provider.embed_documents(["alpha", "beta"])
    second = provider.embed_documents(["alpha", "beta"])
    assert first == second
    assert first[0] != first[1]


def test_fake_provider_preserves_batch_ordering() -> None:
    provider = FakeEmbeddingProvider(dimensions=8)
    texts = ["one", "two", "three"]
    vectors = provider.embed_documents(texts)
    assert len(vectors) == 3
    assert vectors[0] == provider.embed_query("one")
    assert vectors[1] == provider.embed_query("two")
    assert vectors[2] == provider.embed_query("three")


def test_fake_provider_empty_batch() -> None:
    provider = FakeEmbeddingProvider(dimensions=8)
    assert provider.embed_documents([]) == []


def test_query_and_document_embeddings_compatible() -> None:
    provider = FakeEmbeddingProvider(dimensions=8)
    text = "same text for query and document"
    assert provider.embed_query(text) == provider.embed_documents([text])[0]


def test_fake_vectors_have_unit_norm_and_fixed_dimensions() -> None:
    provider = FakeEmbeddingProvider(dimensions=8)
    text = "fixture"
    vector = provider.embed_query(text)
    assert len(vector) == 8
    norm = sum(value * value for value in vector) ** 0.5
    assert abs(norm - 1.0) < 1e-6
    # Same dimensions across different texts
    other = provider.embed_query("other")
    assert len(other) == provider.dimensions


def test_dimension_mismatch_rejected_by_validator() -> None:
    with pytest.raises(EmbeddingProviderError, match="dimension mismatch"):
        validate_embedding_batch([[1.0, 2.0]], expected_count=1, dimensions=3)


def test_batch_size_mismatch_rejected() -> None:
    with pytest.raises(EmbeddingProviderError, match="batch size mismatch"):
        validate_embedding_batch([[1.0]], expected_count=2, dimensions=1)


def test_fake_provider_rejects_non_positive_dimensions() -> None:
    with pytest.raises(EmbeddingProviderError):
        FakeEmbeddingProvider(dimensions=0)


def test_fake_docstring_states_not_semantic() -> None:
    import rag_anchor.embeddings.fake as fake_mod

    class_doc = FakeEmbeddingProvider.__doc__ or ""
    module_doc = fake_mod.__doc__ or ""
    assert "not" in class_doc.lower() or "NOT" in class_doc
    assert "semantic" in module_doc.lower()
