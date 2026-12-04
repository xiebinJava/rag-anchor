"""Run the optional two-question strategy within the evaluation scope."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Literal

from sqlalchemy.orm import Session

from rag_anchor.providers.identity import ModelEvidence
from rag_anchor.rag.db_retrieval import PgHybridRetriever
from rag_anchor.rag.retrieval_models import RetrievalRequest, RetrievalResult
from rag_anchor.rag.subqueries import merge_subquery_results
from rag_anchor.rag.subqueries import split_explicit_questions as _subquestions

type RetrievalStrategy = Literal["direct", "subqueries-v1"]


class DifferentRetrievalSnapshot(Exception):
    """One retrieval lane could not use the same published snapshot."""


def retrieve_for_evaluation(
    retriever: PgHybridRetriever,
    request: RetrievalRequest,
    strategy: RetrievalStrategy,
    *,
    check_snapshot: Callable[[Session], str],
    checkpoint: Callable[[], None],
) -> tuple[RetrievalResult, tuple[ModelEvidence | None, ...]]:
    original = retriever.retrieve(request, check_snapshot=check_snapshot)
    results = [original]
    if strategy == "subqueries-v1":
        for question in _subquestions(request.question):
            checkpoint()
            results.append(
                retriever.retrieve(
                    replace(request, question=question), check_snapshot=check_snapshot
                )
            )
    evidence = tuple(result.embedding_evidence for result in results)
    if len(results) == 1:
        return original, evidence

    if any(
        (result.index_id, result.snapshot_digest)
        != (original.index_id, original.snapshot_digest)
        for result in results
    ):
        raise DifferentRetrievalSnapshot()

    return (
        merge_subquery_results(
            original, results[1:], request.top_k, preserve_original=False
        ),
        evidence,
    )
