"""Compare actual published configurations and observable evaluation results."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel
from sqlalchemy.orm import Session

from rag_anchor.api.exceptions import DocumentImportError
from rag_anchor.evaluation.datasets import (
    EvaluationAccess,
    TextContentKeys,
    same_source_content,
    text_content_keys,
)
from rag_anchor.evaluation.retriever_signature import has_retrieval_component_versions
from rag_anchor.evaluation.run_metrics import (
    EvaluationMetrics,
    RateMetric,
    metric_cohorts,
)
from rag_anchor.evaluation.runs import (
    AvailableEvaluationCase,
    EvaluationRunData,
    PublishedDocumentData,
    RestrictedEvaluationCase,
    VisibleRun,
    visible_runs,
)
from rag_anchor.evaluation.scoring_models import SCORE_KEYS, ScoreKey, ScoreMean
from rag_anchor.evaluation.snapshot import PublishedDocument
from rag_anchor.generation.provider import answer_configuration_has_proof
from rag_anchor.providers.identity import ModelEvidenceCoverage


class ComparedRate(BaseModel):
    baseline: RateMetric
    candidate: RateMetric
    delta: float | None
    reason: str | None


class ComparedScore(BaseModel):
    baseline: ScoreMean
    candidate: ScoreMean
    delta: float | None
    reason: str | None


class ComparedDocument(BaseModel):
    name: str
    baseline: PublishedDocumentData | None
    candidate: PublishedDocumentData | None
    configuration_changed: bool


class ComparedCase(BaseModel):
    case_id: str
    baseline: AvailableEvaluationCase | RestrictedEvaluationCase | None
    candidate: AvailableEvaluationCase | RestrictedEvaluationCase | None
    deteriorated: bool


class EvaluationComparison(BaseModel):
    kind: Literal["controlled", "cross_library", "observation"]
    reasons: list[str]
    baseline: EvaluationRunData
    candidate: EvaluationRunData
    documents: list[ComparedDocument]
    metrics: dict[str, ComparedRate]
    cases: list[ComparedCase]
    scoring_metrics: dict[ScoreKey, ComparedScore] | None = None


def _visible_documents(view: VisibleRun) -> list[PublishedDocument]:
    return [
        document
        for document in view.state.snapshot.corpus.documents
        if document.document_id in view.visible_document_ids
    ]


def _document_groups(
    documents: list[PublishedDocument],
    cross_library: bool,
    text_keys: TextContentKeys,
    text_keys_by_hash: dict[tuple[str, str], set[tuple[str, str]]],
) -> dict[tuple[str, ...], list[PublishedDocument]]:
    groups: dict[tuple[str, ...], list[PublishedDocument]] = defaultdict(list)
    for document in documents:
        if cross_library:
            raw = (document.title, document.content_hash)
            text_key = text_keys.get(document.revision_id)
            if text_key is None:
                equivalents = text_keys_by_hash.get(raw, set())
                if len(equivalents) == 1:
                    text_key = next(iter(equivalents))
            key = (document.title, *text_key) if text_key is not None else raw
        else:
            key = (document.document_id,)
        groups[key].append(document)
    return groups


def _document_data(doc: PublishedDocument) -> PublishedDocumentData:
    return PublishedDocumentData(
        document_id=doc.document_id,
        revision_id=doc.revision_id,
        title=doc.title,
        content_hash=doc.content_hash,
        chunk_config_hash=doc.chunk_config_hash,
        chunk_count=len(doc.chunk_ids),
    )


def _match_documents(
    session: Session,
    baseline: VisibleRun,
    candidate: VisibleRun,
    cross_library: bool,
) -> tuple[list[ComparedDocument], list[str]]:
    old_documents = _visible_documents(baseline)
    new_documents = _visible_documents(candidate)
    old_revisions = {doc.revision_id for doc in old_documents}
    new_revisions = {doc.revision_id for doc in new_documents}
    revisions = (
        old_revisions | new_revisions
        if cross_library
        else old_revisions ^ new_revisions
    )
    text_keys = text_content_keys(session, revisions)
    text_keys_by_hash: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    if cross_library:
        for doc in [*old_documents, *new_documents]:
            text_key = text_keys.get(doc.revision_id)
            if text_key is not None:
                text_keys_by_hash[(doc.title, doc.content_hash)].add(text_key)
    a, b = (
        _document_groups(old_documents, cross_library, text_keys, text_keys_by_hash),
        _document_groups(new_documents, cross_library, text_keys, text_keys_by_hash),
    )
    documents: list[ComparedDocument] = []
    ambiguous = cross_library and any(
        doc.revision_id not in text_keys
        and len(text_keys_by_hash.get((doc.title, doc.content_hash), set())) > 1
        for doc in [*old_documents, *new_documents]
    )
    same_corpus = a.keys() == b.keys()
    for key in sorted(a.keys() | b.keys()):
        left, right = a.get(key, []), b.get(key, [])
        if len(left) > 1 or len(right) > 1:
            ambiguous = True
            documents.extend(
                ComparedDocument(
                    name=item.title,
                    baseline=_document_data(item),
                    candidate=None,
                    configuration_changed=False,
                )
                for item in left
            )
            documents.extend(
                ComparedDocument(
                    name=item.title,
                    baseline=None,
                    candidate=_document_data(item),
                    configuration_changed=False,
                )
                for item in right
            )
            continue
        old, new = left[0] if left else None, right[0] if right else None
        label = old or new
        assert label is not None
        if (
            old is None
            or new is None
            or (
                not cross_library
                and (
                    (old.title, old.source_url, old.access)
                    != (new.title, new.source_url, new.access)
                    or not same_source_content(
                        old.annotation(), new.annotation(), text_keys
                    )
                )
            )
        ):
            same_corpus = False
        documents.append(
            ComparedDocument(
                name=label.title,
                baseline=_document_data(old) if old is not None else None,
                candidate=_document_data(new) if new is not None else None,
                configuration_changed=old is not None
                and new is not None
                and old.chunk_config_hash != new.chunk_config_hash,
            )
        )
    reasons: list[str] = []
    if ambiguous:
        reasons.append("ambiguous_corpus")
    if not same_corpus:
        reasons.append("corpus_changed")
    return documents, reasons


def _rate_values(metrics: EvaluationMetrics) -> dict[str, RateMetric]:
    rates = {
        "document_hit": metrics.document_hit,
        "evidence_hit": metrics.evidence_hit,
        "citation_valid": metrics.citation_valid,
        "no_answer_correct": metrics.no_answer_correct,
    }
    if metrics.citation_evidence_hit is not None:
        rates["citation_evidence_hit"] = metrics.citation_evidence_hit
    return rates


def _metric_gate(
    key: str,
    baseline: VisibleRun,
    candidate: VisibleRun,
    baseline_rows: Sequence[AvailableEvaluationCase],
    candidate_rows: Sequence[AvailableEvaluationCase],
) -> str | None:
    first, next_ = baseline.state.snapshot, candidate.state.snapshot
    a_applies, a_counted, _ = metric_cohorts(baseline_rows, key)
    b_applies, b_counted, _ = metric_cohorts(candidate_rows, key)
    if not a_applies and not b_applies:
        return "no_applicable_cases"
    if a_applies != a_counted or b_applies != b_counted:
        return "incomplete_stage_coverage"
    if a_counted != b_counted:
        return "different_metric_cases"
    build_a = first.corpus.embedding_build_evidence.identity
    build_b = next_.corpus.embedding_build_evidence.identity
    if build_a is None or build_b is None:
        return "embedding_identity_unverified"
    if build_a != build_b or first.corpus.dimensions != next_.corpus.dimensions:
        return "embedding_identity_changed"
    selected_a = [row for row in baseline_rows if row.case_id in a_counted]
    selected_b = [row for row in candidate_rows if row.case_id in b_counted]
    selected = [*selected_a, *selected_b]
    if any(row.embedding_evidence is None for row in selected):
        return "embedding_identity_unverified"
    if any(row.embedding_evidence != build_a for row in selected):
        return "embedding_identity_changed"
    if key in {"citation_valid", "citation_evidence_hit", "no_answer_correct"}:
        called_a = [row for row in selected_a if row.generation_status != "skipped"]
        called_b = [row for row in selected_b if row.generation_status != "skipped"]
        called = [*called_a, *called_b]
        identities = {
            row.answer_evidence.fingerprint
            for row in called
            if row.answer_evidence is not None
        }
        if len(identities) > 1:
            return "answer_identity_changed"
        if any(row.answer_evidence is None for row in called):
            return "answer_identity_unverified"
        if any(
            calls
            and not answer_configuration_has_proof(
                snapshot.answer_configuration, snapshot.answer_version
            )
            for snapshot, calls in ((first, called_a), (next_, called_b))
        ):
            return "answer_configuration_unverified"
        if (
            called_a
            and called_b
            and first.answer_configuration != next_.answer_configuration
        ):
            return "answer_configuration_changed"
    return None


def _scoring_evidence_reason(
    key: ScoreKey, rows: Sequence[AvailableEvaluationCase]
) -> str | None:
    scores = [
        row.scoring.metric(key) if row.scoring is not None else None for row in rows
    ]
    models: list[list[ModelEvidenceCoverage | None]] = [
        [score.judge_evidence if score is not None else None for score in scores],
    ]
    if key == "answer_correctness":
        models.append(
            [
                score.embedding_evidence if score is not None else None
                for score in scores
            ]
        )
    for observations in models:
        present = [item for item in observations if item is not None]
        identities = {
            item.identity.fingerprint for item in present if item.identity is not None
        }
        if len(identities) > 1 or any(item.status == "conflict" for item in present):
            return "scoring_identity_changed"
        if (
            len(present) != len(observations)
            or len(identities) != 1
            or any(
                item.status != "verified" or item.identity is None for item in present
            )
        ):
            return "scoring_identity_unverified"
    return None


def _compare_scoring(
    baseline: VisibleRun,
    candidate: VisibleRun,
    a_rows: Sequence[AvailableEvaluationCase],
    b_rows: Sequence[AvailableEvaluationCase],
    base_reason: str | None,
) -> dict[ScoreKey, ComparedScore] | None:
    left, right = baseline.scoring, candidate.scoring
    if left is None and right is None:
        return None
    applicable_a = [row for row in a_rows if not row.expected_no_answer]
    applicable_b = [row for row in b_rows if not row.expected_no_answer]
    reason = base_reason
    if reason is None:
        if left is None or right is None:
            reason = "scoring_missing"
        elif left.config_key != right.config_key:
            reason = "scoring_configuration_changed"
        elif left.status != "succeeded" or right.status != "succeeded":
            reason = "scoring_not_completed"
        elif {row.case_id for row in applicable_a} != {
            row.case_id for row in applicable_b
        }:
            reason = "different_metric_cases"
        else:
            reason = _metric_gate(
                "citation_valid", baseline, candidate, applicable_a, applicable_b
            )
    result: dict[ScoreKey, ComparedScore] = {}
    for key in SCORE_KEYS:
        first = (
            left.metrics[key]
            if left
            else ScoreMean(mean=None, scored=0, applicable=len(applicable_a))
        )
        second = (
            right.metrics[key]
            if right
            else ScoreMean(mean=None, scored=0, applicable=len(applicable_b))
        )
        missing = first.scored != first.applicable or second.scored != second.applicable
        metric_reason = reason or (
            "scoring_coverage_incomplete"
            if missing
            else _scoring_evidence_reason(key, [*applicable_a, *applicable_b])
        )
        result[key] = ComparedScore(
            baseline=first,
            candidate=second,
            delta=(
                second.mean - first.mean
                if metric_reason is None
                and first.mean is not None
                and second.mean is not None
                else None
            ),
            reason=metric_reason,
        )
    return result


def compare_runs(
    session: Session,
    access: EvaluationAccess,
    baseline_id: str,
    candidate_id: str,
) -> EvaluationComparison:
    if baseline_id == candidate_id:
        raise DocumentImportError("evaluation_comparison_same_run", 409)
    views = visible_runs(session, access, [baseline_id, candidate_id])
    baseline, candidate = views[baseline_id], views[candidate_id]
    a, b = baseline.summary(), candidate.summary()
    first, next_ = baseline.state.snapshot, candidate.state.snapshot
    cross_library = a.knowledge_base_id != b.knowledge_base_id
    documents, corpus_reasons = _match_documents(
        session, baseline, candidate, cross_library
    )
    reasons: list[str] = []
    if cross_library:
        reasons.append("cross_library_observation")
    if a.status != "succeeded" or b.status != "succeeded":
        reasons.append("run_not_completed")
    if any(
        (
            a.restricted_count,
            b.restricted_count,
            a.manifest_restricted_count,
            b.manifest_restricted_count,
        )
    ):
        reasons.append("source_restricted")
    if (first.inputs.dataset_version_id, first.dataset_digest) != (
        next_.inputs.dataset_version_id,
        next_.dataset_digest,
    ):
        reasons.append("dataset_changed")
    if (a.top_k, a.candidate_k) != (b.top_k, b.candidate_k):
        reasons.append("retrieval_parameters_changed")
    if (first.retrieval_version, first.scoring_version) != (
        next_.retrieval_version,
        next_.scoring_version,
    ):
        reasons.append("evaluation_rules_changed")
    elif not has_retrieval_component_versions(first.retrieval_version):
        reasons.append("retrieval_versions_unverified")
    if not cross_library and (
        first.source_scope,
        first.corpus.scope,
        first.annotation_access,
        first.multi_evidence_targets,
    ) != (
        next_.source_scope,
        next_.corpus.scope,
        next_.annotation_access,
        next_.multi_evidence_targets,
    ):
        reasons.append("access_scope_changed")
    reasons.extend(corpus_reasons)

    if a.retrieval_strategy != b.retrieval_strategy:
        if first.corpus != next_.corpus:
            reasons.append("strategy_corpus_changed")
    elif not cross_library and not any(row.configuration_changed for row in documents):
        reasons.append("same_chunk_configuration")

    a_rows = [row for row in baseline.cases if isinstance(row, AvailableEvaluationCase)]
    b_rows = [
        row for row in candidate.cases if isinstance(row, AvailableEvaluationCase)
    ]
    a_metrics, b_metrics = _rate_values(a.metrics), _rate_values(b.metrics)
    metrics: dict[str, ComparedRate] = {}
    for key, left in a_metrics.items():
        right = b_metrics[key]
        reason = (
            reasons[0]
            if reasons
            else _metric_gate(key, baseline, candidate, a_rows, b_rows)
        )
        metrics[key] = ComparedRate(
            baseline=left,
            candidate=right,
            reason=reason,
            delta=(
                right.value - left.value
                if reason is None and left.value is not None and right.value is not None
                else None
            ),
        )
    a_cases, b_cases = (
        {row.case_id: row for row in view.cases} for view in (baseline, candidate)
    )
    cases: list[ComparedCase] = []
    for case_id in dict.fromkeys((*a_cases, *b_cases)):
        old, new = a_cases.get(case_id), b_cases.get(case_id)
        deteriorated = (
            isinstance(old, AvailableEvaluationCase)
            and isinstance(new, AvailableEvaluationCase)
            and old.retrieval_status == new.retrieval_status == "succeeded"
            and old.evidence_rank is not None
            and (new.evidence_rank is None or new.evidence_rank > old.evidence_rank)
        )
        cases.append(
            ComparedCase(
                case_id=case_id, baseline=old, candidate=new, deteriorated=deteriorated
            )
        )
    cases.sort(key=lambda case: not case.deteriorated)
    return EvaluationComparison(
        kind="cross_library"
        if cross_library
        else "observation"
        if reasons or all(metric.delta is None for metric in metrics.values())
        else "controlled",
        reasons=reasons,
        baseline=a,
        candidate=b,
        documents=documents,
        metrics=metrics,
        cases=cases,
        scoring_metrics=_compare_scoring(
            baseline, candidate, a_rows, b_rows, next(iter(reasons), None)
        ),
    )
