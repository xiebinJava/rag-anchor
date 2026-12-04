"""Submit scoring jobs and project their results under run visibility rules."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.api.exceptions import DocumentImportError
from rag_anchor.config import Settings
from rag_anchor.db.models import EvaluationRun, EvaluationScoring, Job
from rag_anchor.evaluation.scoring_config import SCORING_VERSION
from rag_anchor.evaluation.scoring_models import (
    RETRYABLE_SCORE_REASONS,
    SCORE_KEYS,
    CaseScores,
    ScoreKey,
    ScoreMean,
    ScoringAction,
    ScoringConfiguration,
    ScoringReceipt,
    ScoringSummary,
)
from rag_anchor.jobs.evaluation import (
    EVALUATION_PROTOCOL,
    SCORING_CONFIG_FIELD,
    evaluation_worker_ready,
    scoring_config_key,
    scoring_configuration,
)
from rag_anchor.jobs.models import KIND_SCORE_EVALUATION

if TYPE_CHECKING:
    from rag_anchor.evaluation.datasets import EvaluationAccess
    from rag_anchor.evaluation.runs import AvailableEvaluationCase, VisibleRun


def latest_scoring(
    session: Session, run_id: str
) -> tuple[EvaluationScoring, Job] | None:
    result = session.execute(
        select(EvaluationScoring, Job)
        .join(Job, Job.id == EvaluationScoring.job_id)
        .where(EvaluationScoring.run_id == run_id)
        .order_by(Job.created_at.desc(), Job.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    ).first()
    return (result[0], result[1]) if result is not None else None


def available_cases(view: VisibleRun) -> list[AvailableEvaluationCase]:
    from rag_anchor.evaluation.runs import AvailableEvaluationCase

    return [row for row in view.cases if isinstance(row, AvailableEvaluationCase)]


def _action(
    view: VisibleRun,
    key: str | None,
    scores: tuple[EvaluationScoring, Job] | None,
) -> ScoringAction | None:
    from rag_anchor.evaluation.runs import TERMINAL_JOB_STATES

    applicable = [case for case in available_cases(view) if not case.expected_no_answer]
    if key is None or view.state.job.status != "succeeded" or not applicable:
        return None
    if scores is None:
        return "start"
    batch, job = scores
    if job.status not in TERMINAL_JOB_STATES:
        return None
    if batch.config_key != key:
        return "rescore"
    if job.status != "succeeded" or any(
        case.scoring is None
        or any(
            case.scoring.metric(metric).reason in RETRYABLE_SCORE_REASONS
            for metric in SCORE_KEYS
        )
        for case in applicable
    ):
        return "retry"
    return None


def project_scoring(
    session: Session, settings: Settings, view: VisibleRun
) -> VisibleRun:
    key = scoring_config_key(settings) if settings.evaluation_enabled else None
    return _project_scoring(view, latest_scoring(session, view.state.run.id), key)


def _project_scoring(
    view: VisibleRun,
    latest: tuple[EvaluationScoring, Job] | None,
    key: str | None,
) -> VisibleRun:
    if latest is None:
        return replace(
            view,
            scoring_enabled=key is not None,
            scoring_action=_action(view, key, None),
        )
    batch, job = latest
    cases = available_cases(view)
    for case in cases:
        data = batch.scores_json.get(case.case_id)
        case.scoring = (
            CaseScores.unavailable("not_applicable")
            if case.expected_no_answer
            else CaseScores.model_validate(data)
            if data is not None
            else None
        )
    applicable = [case for case in cases if not case.expected_no_answer]
    metrics: dict[ScoreKey, ScoreMean] = {}
    for metric in SCORE_KEYS:
        values = [
            value
            for case in applicable
            if case.scoring is not None
            and (value := case.scoring.metric(metric).value) is not None
        ]
        metrics[metric] = ScoreMean(
            mean=sum(values) / len(values) if values else None,
            scored=len(values),
            applicable=len(applicable),
        )
    configuration = ScoringConfiguration.model_validate(batch.config_json)
    summary = ScoringSummary(
        job_id=job.id,
        status=job.status,
        reason=job.error_message,
        config_key=batch.config_key,
        configuration=configuration,
        rules_outdated=configuration.scoring_version != SCORING_VERSION,
        metrics=metrics,
    )
    return replace(
        view,
        scoring=summary,
        scoring_enabled=key is not None,
        scoring_action=_action(view, key, latest),
    )


def submit_scoring(
    session: Session,
    access: EvaluationAccess,
    run_id: str,
    admin_id: str,
    trace_id: str,
    previous_job_id: str | None,
) -> ScoringReceipt:
    from rag_anchor.evaluation.runs import visible_run

    if not access.settings.evaluation_enabled:
        raise DocumentImportError("evaluation_submissions_disabled", 409)
    view = visible_run(session, access, run_id)
    key = scoring_config_key(access.settings)
    config = scoring_configuration(access.settings)
    if key is None or config is None:
        raise DocumentImportError("scoring_disabled", 409)
    # Serialize submissions and retries on the same source run.
    session.get(EvaluationRun, run_id, with_for_update=True)
    latest = latest_scoring(session, run_id)
    view = _project_scoring(view, latest, key)
    action = view.scoring_action
    previous_scores = {}
    if latest is not None:
        batch, job = latest
        if previous_job_id != job.id or action not in {"retry", "rescore"}:
            return ScoringReceipt(job_id=job.id)
        if action == "retry":
            previous_scores = dict(batch.scores_json)
    elif action != "start" or previous_job_id is not None:
        raise DocumentImportError("scoring_run_unavailable", 409)
    if not evaluation_worker_ready(
        session, key, access.settings.worker_heartbeat_stale_seconds, scoring=True
    ):
        raise DocumentImportError("scoring_worker_unavailable", 503)
    job_id = uuid4().hex
    session.add(
        Job(
            id=job_id,
            kind=KIND_SCORE_EVALUATION,
            status="pending",
            knowledge_base_id=view.state.snapshot.corpus.knowledge_base_id,
            created_by_admin_id=admin_id,
            max_attempts=1,
            payload_json={
                "evaluation_protocol": EVALUATION_PROTOCOL,
                SCORING_CONFIG_FIELD: key,
                "trace_id": trace_id,
            },
        )
    )
    session.flush()
    session.add(
        EvaluationScoring(
            job_id=job_id,
            run_id=run_id,
            config_key=key,
            config_json=config.model_dump(mode="json"),
            scores_json=previous_scores,
        )
    )
    session.commit()
    return ScoringReceipt(job_id=job_id)
