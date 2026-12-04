"""Evidence-grounded metrics over the currently visible evaluation cases."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from math import ceil
from typing import TYPE_CHECKING

from pydantic import BaseModel

if TYPE_CHECKING:
    from rag_anchor.evaluation.runs import AvailableEvaluationCase


class RateMetric(BaseModel):
    numerator: int
    denominator: int
    applicable: int
    value: float | None
    coverage: float | None


class LatencyMetric(BaseModel):
    samples: int
    p50_ms: float | None
    p95_ms: float | None


class EvaluationMetrics(BaseModel):
    document_hit: RateMetric
    evidence_hit: RateMetric
    citation_valid: RateMetric
    citation_evidence_hit: RateMetric | None = None
    no_answer_correct: RateMetric
    retrieval_latency: LatencyMetric
    answer_latency: LatencyMetric


type CasePredicate = Callable[["AvailableEvaluationCase"], bool]
RATE_RULES: dict[str, tuple[CasePredicate, CasePredicate, CasePredicate]] = {
    "document_hit": (
        lambda item: not item.expected_no_answer,
        lambda item: item.retrieval_status == "succeeded",
        lambda item: item.document_rank is not None,
    ),
    "evidence_hit": (
        lambda item: not item.expected_no_answer,
        lambda item: item.retrieval_status == "succeeded",
        lambda item: item.evidence_rank is not None,
    ),
    "citation_valid": (
        # A failed or unfinished recall leaves citation applicability unresolved.
        lambda item: (
            item.retrieval_status != "succeeded"
            or (bool(item.hits) and item.no_answer is not True)
        ),
        lambda item: item.citation_status in {"passed", "failed"},
        lambda item: item.citation_status == "passed",
    ),
    "citation_evidence_hit": (
        lambda item: bool(item.required_evidence),
        lambda item: all(
            evidence.cited is not None for evidence in item.required_evidence
        ),
        lambda item: all(evidence.cited is True for evidence in item.required_evidence),
    ),
    "no_answer_correct": (
        lambda item: item.expected_no_answer,
        lambda item: item.no_answer is not None,
        lambda item: (
            item.no_answer is True and not item.answer and not item.citation_chunk_ids
        ),
    ),
}


def metric_cohorts(
    rows: Sequence[AvailableEvaluationCase], key: str
) -> tuple[set[str], set[str], set[str]]:
    applies, complete, passed = RATE_RULES[key]
    relevant, counted, hits = set[str](), set[str](), set[str]()
    for item in rows:
        if applies(item):
            relevant.add(item.case_id)
            if complete(item):
                counted.add(item.case_id)
                if passed(item):
                    hits.add(item.case_id)
    return relevant, counted, hits


def _metric(rows: Sequence[AvailableEvaluationCase], key: str) -> RateMetric:
    applicable, counted, hits = metric_cohorts(rows, key)
    return RateMetric(
        numerator=len(hits),
        denominator=len(counted),
        applicable=len(applicable),
        value=len(hits) / len(counted) if counted else None,
        coverage=len(counted) / len(applicable) if applicable else None,
    )


def _latency(values: list[float]) -> LatencyMetric:
    values.sort()
    return LatencyMetric(
        samples=len(values),
        p50_ms=values[ceil(len(values) * 0.50) - 1] if values else None,
        p95_ms=values[ceil(len(values) * 0.95) - 1] if values else None,
    )


def evaluation_metrics(rows: Sequence[AvailableEvaluationCase]) -> EvaluationMetrics:
    return EvaluationMetrics(
        document_hit=_metric(rows, "document_hit"),
        evidence_hit=_metric(rows, "evidence_hit"),
        citation_valid=_metric(rows, "citation_valid"),
        citation_evidence_hit=_metric(rows, "citation_evidence_hit"),
        no_answer_correct=_metric(rows, "no_answer_correct"),
        retrieval_latency=_latency(
            [
                row.retrieval_ms
                for row in rows
                if row.retrieval_status == "succeeded" and row.retrieval_ms is not None
            ]
        ),
        answer_latency=_latency(
            [
                row.generation_ms
                for row in rows
                if row.no_answer is not None and row.generation_ms is not None
            ]
        ),
    )
