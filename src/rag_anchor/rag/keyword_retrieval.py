"""Deterministic lexical / keyword retrieval."""

from __future__ import annotations

from dataclasses import dataclass

from rag_anchor.rag.models import Chunk
from rag_anchor.rag.retrieval import rank_lexical
from rag_anchor.rag.retrieval_models import RetrievalRequest, RetrievalResult

KEYWORD_RETRIEVER_VERSION = "keyword-lexical-v1"


@dataclass(frozen=True, slots=True)
class KeywordRetriever:
    """Preserve the baseline deterministic lexical ranking as a Retriever."""

    chunks: tuple[Chunk, ...]
    version: str = KEYWORD_RETRIEVER_VERSION

    def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        scoped = self.chunks
        if request.document_ids:
            allowed = set(request.document_ids)
            scoped = tuple(chunk for chunk in scoped if chunk.document_id in allowed)

        ranked = rank_lexical(request.question, scoped)
        total_candidates = len(ranked)
        items = ranked[: request.top_k]
        return RetrievalResult(
            items=items,
            retriever_version=self.version,
            total_candidates=total_candidates,
            no_match=len(items) == 0,
        )
