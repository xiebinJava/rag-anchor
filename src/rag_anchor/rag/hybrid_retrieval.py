"""Hybrid retrieval that fuses vector and keyword rankings."""

from __future__ import annotations

from dataclasses import dataclass

from rag_anchor.rag.ranking import (
    RRF_FUSION_VERSION,
    prioritize_field_values,
    reciprocal_rank_fusion,
)
from rag_anchor.rag.retrieval_models import RetrievalRequest, RetrievalResult, Retriever

# The '+' separator is reserved for the optional subquery strategy suffix.
HYBRID_RETRIEVER_VERSION = f"hybrid-{RRF_FUSION_VERSION}-field-values-v2"


@dataclass(frozen=True, slots=True)
class HybridRetriever:
    """Fuse configured child retrievers with RRF (weights not public API)."""

    vector_retriever: Retriever
    keyword_retriever: Retriever
    version: str = HYBRID_RETRIEVER_VERSION

    def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        candidate_request = RetrievalRequest(
            question=request.question,
            knowledge_base_id=request.knowledge_base_id,
            top_k=max(request.top_k, request.candidate_k),
            candidate_k=request.candidate_k,
            document_ids=request.document_ids,
            active_only=request.active_only,
        )
        vector_result = self.vector_retriever.retrieve(candidate_request)
        keyword_result = self.keyword_retriever.retrieve(candidate_request)
        fused = reciprocal_rank_fusion((vector_result.items, keyword_result.items))
        fused = prioritize_field_values(
            request.question, fused, vector_result.items, request.top_k
        )
        total_candidates = len(fused)
        items = fused[: request.top_k]
        return RetrievalResult(
            items=items,
            candidates=fused,
            retriever_version=self.version,
            total_candidates=total_candidates,
            no_match=len(items) == 0,
            embedding_evidence=vector_result.embedding_evidence,
        )
