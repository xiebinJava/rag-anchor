"""Execute evaluation datasets against a query service."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Literal

from rag_anchor.evaluation.metrics import (
    citation_resolution_rate,
    grounded_answer_rate,
    no_answer_precision,
    retrieval_recall_at_k,
)
from rag_anchor.evaluation.models import EvaluationReport, load_evaluation_dataset
from rag_anchor.rag.hybrid_retrieval import HybridRetriever
from rag_anchor.rag.keyword_retrieval import KeywordRetriever
from rag_anchor.rag.models import Chunk
from rag_anchor.rag.query import QueryService
from rag_anchor.rag.retrieval import chunk_documents
from rag_anchor.rag.source import MarkdownFixtureSource
from rag_anchor.rag.vector_retrieval import (
    VectorRetriever,
    build_fixed_vector_store,
    load_fixed_embedding_fixture,
)

RECALL_AT_K = 3


def _percentile(sorted_values: list[float], percentile: float) -> float:
    """Linear-interpolation percentile for a non-empty ascending list."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (percentile / 100.0) * (len(sorted_values) - 1)
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    weight = rank - low
    return sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight


def _latency_metrics(latencies: list[float]) -> dict[str, float]:
    """Mean plus max/P50/P95; ``latency_ms`` stays the mean for compatibility."""
    if not latencies:
        return {
            "latency_ms": 0.0,
            "latency_ms_max": 0.0,
            "latency_ms_p50": 0.0,
            "latency_ms_p95": 0.0,
        }
    ordered = sorted(latencies)
    return {
        "latency_ms": sum(ordered) / len(ordered),
        "latency_ms_max": ordered[-1],
        "latency_ms_p50": _percentile(ordered, 50.0),
        "latency_ms_p95": _percentile(ordered, 95.0),
    }


LEXICAL_RETRIEVER_VERSION = "keyword-lexical-v1"
FIXED_INDEX_VERSION_ID = "fixed-index"
FIXED_EMBEDDINGS_RELATIVE = Path("fixtures/evaluation/embeddings.json")


class EvaluationRunner:
    """Run a versioned dataset and compute quality metrics."""

    def run(
        self,
        dataset_path: Path,
        service: QueryService,
        embedding_mode: Literal["lexical", "fixed_vector"] | None = None,
        *,
        repo_root: Path | None = None,
    ) -> EvaluationReport:
        return run_evaluation(
            dataset_path,
            service,
            embedding_mode=embedding_mode,
            repo_root=repo_root,
        )


def _chunk_index_for_root(knowledge_root: Path) -> dict[str, Chunk]:
    source = MarkdownFixtureSource(knowledge_root)
    return {chunk.chunk_id: chunk for chunk in chunk_documents(source.load_documents())}


def build_fixed_vector_query_service(
    knowledge_root: Path,
    *,
    embeddings_path: Path,
    default_knowledge_base_id: str = "default",
) -> tuple[QueryService, str]:
    """Build a QueryService that retrieves with fixed fixture vectors + keyword."""

    table = load_fixed_embedding_fixture(embeddings_path)
    source = MarkdownFixtureSource(knowledge_root)
    chunks = chunk_documents(source.load_documents())
    store = build_fixed_vector_store(
        chunks,
        table,
        knowledge_base_id=default_knowledge_base_id,
        index_version_id=FIXED_INDEX_VERSION_ID,
    )
    vector = VectorRetriever(
        vector_store=store,
        embedder=table,
        knowledge_base_id=default_knowledge_base_id,
        index_version_id=FIXED_INDEX_VERSION_ID,
        min_similarity=0.15,
    )
    keyword = KeywordRetriever(chunks)
    hybrid = HybridRetriever(vector_retriever=vector, keyword_retriever=keyword)
    service = QueryService(
        source,
        retriever=hybrid,
        default_knowledge_base_id=default_knowledge_base_id,
    )
    return service, table.embedding_version


def run_evaluation(
    dataset_path: Path,
    service: QueryService,
    embedding_mode: Literal["lexical", "fixed_vector"] | None = None,
    *,
    repo_root: Path | None = None,
) -> EvaluationReport:
    root = repo_root or Path(__file__).resolve().parents[3]
    dataset = load_evaluation_dataset(dataset_path, repo_root=root)
    mode = embedding_mode or dataset.embedding_mode

    embedding_version: str | None = None
    retriever_version = LEXICAL_RETRIEVER_VERSION
    active_service = service

    if mode == "fixed_vector":
        from rag_anchor.rag.hybrid_retrieval import HYBRID_RETRIEVER_VERSION

        embeddings_path = root / FIXED_EMBEDDINGS_RELATIVE
        active_service, embedding_version = build_fixed_vector_query_service(
            dataset.knowledge_root,
            embeddings_path=embeddings_path,
        )
        retriever_version = HYBRID_RETRIEVER_VERSION
    elif mode != "lexical":
        msg = f"unsupported embedding_mode: {mode}"
        raise ValueError(msg)

    chunk_index = _chunk_index_for_root(dataset.knowledge_root)
    failed_case_ids: list[str] = []
    recall_inputs: list[tuple[tuple[str, ...], tuple[str, ...], bool]] = []
    citation_inputs: list[tuple[bool, bool]] = []
    grounded_inputs: list[tuple[bool, bool, bool]] = []
    no_answer_inputs: list[tuple[bool, bool]] = []
    latencies: list[float] = []

    for case in dataset.cases:
        started = time.perf_counter()
        result = active_service.query(case.question, case.top_k)
        latencies.append((time.perf_counter() - started) * 1000)

        retrieved_documents = tuple(
            dict.fromkeys(item.chunk.document_id for item in result.evidence)
        )
        recall_inputs.append(
            (case.expected_document_ids, retrieved_documents, case.is_no_answer)
        )

        # Task 6+: citation metrics use the validated cited set, not full evidence.
        if case.is_no_answer:
            citations_resolved = True
        else:
            citations_resolved = bool(result.cited_chunks) and all(
                item.chunk.chunk_id in chunk_index for item in result.cited_chunks
            )
        citation_inputs.append((not case.is_no_answer, citations_resolved))

        has_answer = result.answer is not None and result.answer.strip() != ""
        grounded = (
            citations_resolved
            and has_answer
            and bool(result.cited_chunks)
            and not result.no_answer
        )
        grounded_inputs.append((case.is_no_answer, has_answer, grounded))

        no_answer_correct = result.no_answer and not has_answer
        no_answer_inputs.append((case.is_no_answer, no_answer_correct))

        case_passed = True
        if case.is_no_answer:
            if not no_answer_correct:
                case_passed = False
        else:
            top_documents = retrieved_documents[:RECALL_AT_K]
            if not all(
                doc_id in top_documents for doc_id in case.expected_document_ids
            ):
                case_passed = False
            if not grounded:
                case_passed = False

        if not case_passed:
            failed_case_ids.append(case.case_id)

    metrics = {
        f"retrieval_recall_at_{RECALL_AT_K}": retrieval_recall_at_k(
            tuple(recall_inputs),
            k=RECALL_AT_K,
        ),
        "citation_resolution_rate": citation_resolution_rate(tuple(citation_inputs)),
        "grounded_answer_rate": grounded_answer_rate(tuple(grounded_inputs)),
        "no_answer_precision": no_answer_precision(tuple(no_answer_inputs)),
        **_latency_metrics(latencies),
    }

    return EvaluationReport(
        dataset_version=dataset.dataset_version,
        retriever_version=retriever_version,
        embedding_version=embedding_version,
        metrics=metrics,
        failed_case_ids=tuple(failed_case_ids),
    )
