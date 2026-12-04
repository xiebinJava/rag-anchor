"""Deterministic local Fake Embedding Provider for tests and CI.

This provider is NOT a semantic-quality model. Vectors are derived from a
stable hash of the UTF-8 text so pipelines, batching, dimensions, persistence,
and publish rules can be verified offline without network calls or API keys.
Do not use Fake Embedding results to claim retrieval quality.
"""

from __future__ import annotations

import hashlib
import math
import struct
from collections.abc import Sequence
from dataclasses import dataclass

from rag_anchor.embeddings.provider import (
    EmbeddingProviderError,
    ObservedEmbeddingBatch,
    validate_embedding_batch,
)
from rag_anchor.providers.identity import ModelEvidence, fake_evidence

DEFAULT_FAKE_DIMENSIONS = 8
DEFAULT_FAKE_MODEL_KEY = "fake-hash-v1"
DEFAULT_FAKE_EMBEDDING_VERSION = "fake-v1"


def _hash_vector(text: str, dimensions: int) -> list[float]:
    """Map text to a deterministic L2-normalized float vector of ``dimensions``.

    Algorithm (documented for reproducibility; not semantic):
    1. SHA-256 digest of UTF-8 ``text``.
    2. Expand by hashing ``digest || counter`` until ``dimensions`` float32
       values are filled (little-endian unpack of digest bytes).
    3. L2-normalize; if the norm is zero, return a unit vector on axis 0.
    """

    if dimensions <= 0:
        raise EmbeddingProviderError("dimensions must be positive")

    values: list[float] = []
    counter = 0
    seed = text.encode("utf-8")
    while len(values) < dimensions:
        digest = hashlib.sha256(seed + counter.to_bytes(4, "big")).digest()
        counter += 1
        for offset in range(0, len(digest) - (len(digest) % 4), 4):
            if len(values) >= dimensions:
                break
            # Map uint32 into (-1, 1) via signed interpretation of upper bits.
            (raw,) = struct.unpack_from(">I", digest, offset)
            values.append((raw / 0xFFFFFFFF) * 2.0 - 1.0)

    norm = math.sqrt(sum(value * value for value in values))
    if norm == 0.0:
        unit = [0.0] * dimensions
        unit[0] = 1.0
        return unit
    return [value / norm for value in values]


@dataclass(slots=True)
class FakeEmbeddingProvider:
    """Local hash-based embeddings for offline contract and integration tests.

    NOT semantic quality — process/pipeline verification only.
    """

    dimensions: int = DEFAULT_FAKE_DIMENSIONS
    model_key: str = DEFAULT_FAKE_MODEL_KEY
    embedding_version: str = DEFAULT_FAKE_EMBEDDING_VERSION

    def __post_init__(self) -> None:
        if self.dimensions <= 0:
            raise EmbeddingProviderError("dimensions must be positive")

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        vectors = [_hash_vector(text, self.dimensions) for text in texts]
        validate_embedding_batch(
            vectors, expected_count=len(texts), dimensions=self.dimensions
        )
        return vectors

    def embed_query(self, text: str) -> list[float]:
        vectors = self.embed_documents([text])
        return vectors[0]

    def _evidence(self) -> ModelEvidence:
        return fake_evidence(
            "embedding", self.model_key, self.embedding_version, self.dimensions
        )

    def embed_documents_observed(self, texts: Sequence[str]) -> ObservedEmbeddingBatch:
        return ObservedEmbeddingBatch(
            self.embed_documents(texts), (self._evidence(),) if texts else ()
        )

    def embed_queries_observed(self, texts: Sequence[str]) -> ObservedEmbeddingBatch:
        return self.embed_documents_observed(texts)

    def embed_query_observed(self, text: str) -> tuple[list[float], ModelEvidence]:
        return self.embed_query(text), self._evidence()
