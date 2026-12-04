"""Domain models for the deterministic query path."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Document:
    """A source document that can be split into retrievable chunks."""

    document_id: str
    title: str
    source_url: str
    content: str


@dataclass(frozen=True, slots=True)
class Chunk:
    """A source paragraph with stable citation metadata."""

    chunk_id: str
    document_id: str
    title: str
    source_url: str
    text: str
    position: int
    revision_id: str = ""


@dataclass(frozen=True, slots=True)
class RetrievedChunk:
    """A chunk ranked by a retriever."""

    chunk: Chunk
    score: float


@dataclass(frozen=True, slots=True)
class QueryResult:
    """The internal result used to build the public query response.

    ``evidence`` is the full retrieval candidate list (for evaluation and
    diagnostics). ``cited_chunks`` is the validated cited set used for the
    public ``citations`` field from Task 6 onward.
    """

    answer: str | None
    evidence: tuple[RetrievedChunk, ...]
    no_answer: bool
    cited_chunks: tuple[RetrievedChunk, ...] = ()
    retriever_version: str | None = None
    embedding_version: str | None = None
    generator_version: str | None = None
    generator_model_key: str | None = None
    generation_latency_ms: float | None = None
    embedding_provider: str | None = None
    embedding_model_key: str | None = None
    answer_provider: str | None = None
