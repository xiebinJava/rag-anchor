"""Offline checks of the comparison returned for completed evaluation runs."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock, patch

import pytest
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.config import Settings
from rag_anchor.db.models import EvaluationRun, EvaluationRunCase, Job
from rag_anchor.embeddings.provider import EmbeddingProviderError
from rag_anchor.evaluation.comparison import EvaluationComparison, compare_runs
from rag_anchor.evaluation.datasets import (
    AccessProof,
    BoundDatasetCase,
    EvaluationAccess,
)
from rag_anchor.evaluation.execution import EvaluationExecution, SnapshotChanged
from rag_anchor.evaluation.runs import (
    AvailableEvaluationCase,
    EvaluationHit,
    RunState,
    VisibleRun,
)
from rag_anchor.evaluation.snapshot import (
    EvaluationInput,
    EvaluationSnapshot,
    PublishedCorpus,
    PublishedDocument,
)
from rag_anchor.generation.provider import answer_configuration
from rag_anchor.jobs.lease import ExecutionContext
from rag_anchor.providers.identity import (
    evidence_coverage,
    fake_evidence,
    provider_evidence,
)
from rag_anchor.rag.db_retrieval import PgHybridRetriever
from rag_anchor.rag.hybrid_retrieval import HYBRID_RETRIEVER_VERSION
from rag_anchor.rag.keyword_retrieval import KEYWORD_RETRIEVER_VERSION
from rag_anchor.rag.vector_retrieval import VECTOR_RETRIEVER_VERSION

_SETTINGS = Settings(database_url="unused")
_EMBEDDING = fake_evidence("embedding", "synthetic", "v1", 8)
_ANSWER = fake_evidence("answer", "synthetic", "v1")

_GATEWAY_URL = "https://models.example.invalid/answer"
_GATEWAY_SETTINGS = replace(
    _SETTINGS,
    answer_provider="http_json",
    answer_model_key="synthetic-gateway",
    answer_version="declared-v1",
    answer_endpoint=_GATEWAY_URL,
    answer_token="test-token",
)


def _answered(case_id: str, side: str) -> AvailableEvaluationCase:
    chunk_id = f"chunk-{side}"
    return AvailableEvaluationCase(
        case_id=case_id,
        user_input="How long are reports retained?",
        reference="14 days",
        expected_no_answer=False,
        expected_document="Handbook",
        evidence_anchor="Reports are retained for 14 days.",
        retrieval_status="succeeded",
        generation_status="succeeded",
        document_rank=1,
        evidence_rank=1,
        hits=[
            EvaluationHit(
                chunk_id=chunk_id,
                document_id="handbook",
                revision_id=f"revision-{side}",
                rank=1,
                score=1.0,
            )
        ],
        answer="14 days",
        no_answer=False,
        citation_chunk_ids=[chunk_id],
        citation_status="passed",
        retrieval_ms=1,
        generation_ms=2,
        retrieval_error=None,
        generation_error=None,
        embedding_evidence=_EMBEDDING,
        answer_evidence=_ANSWER,
    )


def _run(
    side: str,
    *cases: AvailableEvaluationCase,
    settings: Settings = _SETTINGS,
) -> VisibleRun:
    snapshot = EvaluationSnapshot(
        inputs=EvaluationInput(
            dataset_id="dataset", dataset_version_id="version-1", knowledge_base_id="kb"
        ),
        dataset_name="Retention checks",
        dataset_version_number=1,
        dataset_digest="dataset-content",
        source_id="kb",
        source_scope=None,
        annotation_access={},
        target_documents={},
        corpus=PublishedCorpus(
            knowledge_base_id="kb",
            name="Reports",
            index_id=f"index-{side}",
            scope=None,
            embedding_model="synthetic",
            embedding_version="v1",
            dimensions=8,
            embedding_build_evidence=evidence_coverage([_EMBEDDING]),
            documents=[
                PublishedDocument(
                    document_id="handbook",
                    revision_id=f"revision-{side}",
                    content_hash="same-source-text",
                    title="Handbook",
                    source_url="",
                    chunk_config_hash=f"config-{side}",
                    chunk_ids=[f"chunk-{side}"],
                    access=AccessProof(),
                )
            ],
        ),
        answer_model=settings.answer_model_key,
        answer_version=settings.answer_version,
        answer_configuration=answer_configuration(settings),
        worker_config="test-worker-config",
    )
    now = datetime.now(UTC)
    run = EvaluationRun(id=side, created_at=now)
    job = Job(id=f"job-{side}", status="succeeded", finished_at=now)
    return VisibleRun(
        RunState(run, job, snapshot, []), list(cases), {"handbook"}, set()
    )


def _compare(baseline: VisibleRun, candidate: VisibleRun) -> EvaluationComparison:
    # The visibility projection is supplied in memory. The comparison and its
    # summaries use the same entry point as the admin API.
    with (
        Session() as session,
        patch("rag_anchor.evaluation.comparison.text_content_keys", return_value={}),
        patch(
            "rag_anchor.evaluation.comparison.visible_runs",
            return_value={"a": baseline, "b": candidate},
        ),
    ):
        access = EvaluationAccess(sessionmaker(), _SETTINGS)
        return compare_runs(session, access, "a", "b")


def test_citation_delta_requires_retrieval_to_resolve_applicability() -> None:
    timed_out = _answered("Q2", "a").model_copy(
        update={
            "retrieval_status": "failed",
            "generation_status": "skipped",
            "document_rank": None,
            "evidence_rank": None,
            "hits": [],
            "answer": None,
            "no_answer": None,
            "citation_chunk_ids": [],
            "citation_status": "unavailable",
            "retrieval_ms": None,
            "generation_ms": None,
            "retrieval_error": "embedding_failed",
            "embedding_evidence": None,
            "answer_evidence": None,
        }
    )
    report = _compare(
        _run("a", _answered("Q1", "a"), timed_out),
        _run("b", _answered("Q1", "b"), timed_out),
    )

    citations = report.metrics["citation_valid"]
    assert citations.baseline.numerator == citations.candidate.numerator == 1
    assert citations.baseline.denominator == citations.candidate.denominator == 1
    assert citations.baseline.applicable == citations.candidate.applicable == 2
    assert citations.baseline.coverage == citations.candidate.coverage == 0.5
    assert citations.delta is None
    assert citations.reason == "incomplete_stage_coverage"


def _gateway_case(
    case_id: str, side: str, deployment: str | None
) -> AvailableEvaluationCase:
    evidence = provider_evidence(
        "http_json",
        deployment,
        model=_GATEWAY_SETTINGS.answer_model_key,
        endpoint=_GATEWAY_URL,
    )
    return _answered(case_id, side).model_copy(update={"answer_evidence": evidence})


@pytest.mark.parametrize(
    ("candidate_deployments", "reason"),
    [
        (("snapshot-a", "snapshot-a"), "answer_configuration_unverified"),
        (("snapshot-b", None), "answer_identity_changed"),
    ],
)
def test_gateway_citation_delta_checks_configuration_and_deployment_separately(
    candidate_deployments: tuple[str, str | None], reason: str
) -> None:
    baseline = _run(
        "a",
        _gateway_case("Q1", "a", "snapshot-a"),
        _gateway_case("Q2", "a", "snapshot-a"),
        settings=_GATEWAY_SETTINGS,
    )
    candidate = _run(
        "b",
        _gateway_case("Q1", "b", candidate_deployments[0]),
        _gateway_case("Q2", "b", candidate_deployments[1]),
        settings=_GATEWAY_SETTINGS,
    )

    report = _compare(baseline, candidate)
    citations = report.metrics["citation_valid"]
    assert citations.baseline.value == citations.candidate.value == 1.0
    assert citations.delta is None
    assert citations.reason == reason
    assert report.metrics["evidence_hit"].delta == 0.0


@pytest.mark.parametrize("call_gateway", [False, True])
def test_no_answer_delta_checks_gateway_proof_only_on_calls(
    call_gateway: bool,
) -> None:
    no_answer = _gateway_case("N1", "b", "snapshot-a").model_copy(
        update={
            "expected_no_answer": True,
            "reference": None,
            "expected_document": None,
            "evidence_anchor": None,
            "document_rank": None,
            "evidence_rank": None,
            "answer": None,
            "no_answer": True,
            "citation_chunk_ids": [],
            "citation_status": "not_applicable",
        }
    )
    skipped = no_answer.model_copy(
        update={"hits": [], "generation_status": "skipped", "answer_evidence": None}
    )
    report = _compare(
        _run("a", skipped, settings=_GATEWAY_SETTINGS),
        _run("b", no_answer if call_gateway else skipped, settings=_GATEWAY_SETTINGS),
    )

    no_answer_correct = report.metrics["no_answer_correct"]
    assert no_answer_correct.baseline.value == no_answer_correct.candidate.value == 1.0
    if call_gateway:
        assert no_answer_correct.delta is None
        assert no_answer_correct.reason == "answer_configuration_unverified"
    else:
        assert no_answer_correct.delta == 0.0
        assert no_answer_correct.reason is None


def test_changed_embedding_deployment_in_a_rejected_response_stops_retrieval() -> None:
    state = _run("a").state
    case = BoundDatasetCase(
        case_id="N1",
        source_row=2,
        user_input="Who runs the weekend shift?",
        expected_no_answer=True,
        reference=None,
        expected_document=None,
        evidence_anchor=None,
    )
    row = EvaluationRunCase(
        run_id="a",
        case_id=case.case_id,
        retrieval_status="pending",
        generation_status="pending",
    )
    rejected = EmbeddingProviderError(
        "remote embedding version does not match configuration"
    )
    rejected.model_evidence = fake_evidence("embedding", "synthetic", "v2", 8)
    retriever = Mock(spec=PgHybridRetriever)
    retriever.retrieve.side_effect = rejected
    lease = Mock(
        spec=ExecutionContext, job_id=state.job.id, session_factory=sessionmaker()
    )

    with (
        Session() as session,
        patch("rag_anchor.evaluation.execution.load_run", return_value=state),
        patch(
            "rag_anchor.evaluation.execution.build_default_pg_retriever",
            return_value=retriever,
        ),
        patch.object(
            EvaluationExecution, "transaction", return_value=nullcontext(session)
        ),
        patch.object(EvaluationExecution, "case_row", return_value=row),
    ):
        execution = EvaluationExecution(_SETTINGS, lease, state.run.id)
        with pytest.raises(
            SnapshotChanged, match="evaluation_embedding_identity_mismatch"
        ):
            execution.retrieve(case)

    assert row.retrieval_json is None


def test_evaluation_snapshot_requires_versions_for_both_retrieval_arms() -> None:
    a = _run("a", _answered("Q1", "a"))
    b = _run("b", _answered("Q1", "b"))
    legacy = replace(
        a,
        state=replace(
            a.state,
            snapshot=a.state.snapshot.model_copy(
                update={"retrieval_version": HYBRID_RETRIEVER_VERSION}
            ),
        ),
    )

    components = set(b.state.snapshot.retrieval_version.split("/"))
    assert {
        HYBRID_RETRIEVER_VERSION,
        KEYWORD_RETRIEVER_VERSION,
        VECTOR_RETRIEVER_VERSION,
    } <= components
    report = _compare(legacy, b)
    assert report.metrics["evidence_hit"].delta is None
    assert report.metrics["evidence_hit"].reason == "evaluation_rules_changed"

    legacy_candidate = replace(
        b,
        state=replace(
            b.state,
            snapshot=b.state.snapshot.model_copy(
                update={"retrieval_version": HYBRID_RETRIEVER_VERSION}
            ),
        ),
    )
    legacy_report = _compare(legacy, legacy_candidate)
    assert legacy_report.metrics["evidence_hit"].delta is None
    assert (
        legacy_report.metrics["evidence_hit"].reason == "retrieval_versions_unverified"
    )


def test_matching_local_answer_configuration_allows_citation_delta() -> None:
    report = _compare(
        _run("a", _answered("Q1", "a")),
        _run("b", _answered("Q1", "b")),
    )
    assert report.metrics["citation_valid"].delta == 0.0
    assert report.metrics["citation_valid"].reason is None


@pytest.mark.parametrize(
    ("case", "expected_delta", "reason"),
    [
        ("matched", 0.25, None),
        ("changed_scorer", None, "scoring_configuration_changed"),
        ("missing_score", None, "scoring_coverage_incomplete"),
        ("missing_judge", None, "scoring_identity_unverified"),
        ("changed_judge", None, "scoring_identity_changed"),
        ("changed_embedding", 0.25, None),
    ],
)
def test_compare_ragas_scores_only_for_same_scoring_cohort(
    case: str, expected_delta: float | None, reason: str | None
) -> None:
    from rag_anchor.evaluation.scoring_models import (
        CaseScores,
        MetricScore,
        ScoreMean,
        ScoringConfiguration,
        ScoringSummary,
    )

    configuration = ScoringConfiguration(
        ragas_version="0.4.3",
        scoring_version="ragas-collections-v1",
        judge_model="synthetic",
        judge_version="v1",
        embedding_model="synthetic",
        embedding_version="v1",
        embedding_dimensions=8,
    )

    def saved(side: str, value: float | None, key: str = "config") -> VisibleRun:
        row = _answered("Q1", side)
        judge = evidence_coverage(
            [
                None
                if case == "missing_judge" and side == "b"
                else fake_evidence(
                    "judge",
                    "changed" if case == "changed_judge" and side == "b" else "same",
                )
            ]
        )
        embedding = evidence_coverage(
            [
                fake_evidence(
                    "scoring-embedding",
                    "changed"
                    if case == "changed_embedding" and side == "b"
                    else "same",
                )
            ]
        )
        row.scoring = CaseScores(
            faithfulness=MetricScore(value=value, judge_evidence=judge),
            answer_correctness=MetricScore(
                value=value, judge_evidence=judge, embedding_evidence=embedding
            ),
        )
        metric = ScoreMean(mean=value, scored=int(value is not None), applicable=1)
        return replace(
            _run(side, row),
            scoring=ScoringSummary(
                job_id="score-" + side,
                status="succeeded",
                reason=None,
                config_key=key,
                configuration=configuration,
                metrics={"faithfulness": metric, "answer_correctness": metric},
            ),
        )

    result = _compare(
        saved("a", 0.50),
        saved(
            "b",
            None if case == "missing_score" else 0.75,
            "changed" if case == "changed_scorer" else "config",
        ),
    )
    assert result.scoring_metrics is not None
    metric = result.scoring_metrics["faithfulness"]
    assert metric.baseline.mean == 0.50
    assert metric.delta == expected_delta
    assert metric.reason == reason

    correctness = result.scoring_metrics["answer_correctness"]
    if case == "changed_embedding":
        assert correctness.delta is None
        assert correctness.reason == "scoring_identity_changed"
    else:
        assert correctness.delta == expected_delta
        assert correctness.reason == reason


def test_evaluation_worker_identity_tracks_effective_openai_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rag_anchor.generation import openai
    from rag_anchor.jobs.evaluation import evaluation_config_key

    settings = Settings(
        database_url="postgresql+psycopg://unused",
        answer_provider="openai",
        answer_model_key="synthetic",
        answer_version="test-v1",
        answer_endpoint="https://example.invalid/v1/responses",
        answer_token="synthetic-token",
    )
    current = evaluation_config_key(settings)
    previous_configuration = openai.openai_answer_configuration()
    monkeypatch.setattr(
        openai,
        "openai_answer_configuration",
        lambda: {**previous_configuration, "instructions": "Previous prompt."},
    )
    assert evaluation_config_key(settings) != current
