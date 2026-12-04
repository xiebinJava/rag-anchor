"""Shared identity for evaluation submission and Worker compatibility."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from importlib.metadata import PackageNotFoundError, version

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql import ColumnElement, Select

from rag_anchor.config import Settings
from rag_anchor.db.models import EvaluationRun, EvaluationScoring, Job, WorkerHeartbeat
from rag_anchor.evaluation.scoring_config import (
    CORRECTNESS_WEIGHTS,
    RAGAS_VERSION,
    SCORING_VERSION,
)
from rag_anchor.evaluation.scoring_models import ScoringConfiguration
from rag_anchor.fingerprints import canonical_digest
from rag_anchor.generation.provider import answer_configuration
from rag_anchor.jobs.models import KIND_EVALUATE_DATASET, KIND_SCORE_EVALUATION
from rag_anchor.providers.identity import model_service_key

EVALUATION_PROTOCOL = 1
SCORING_CONFIG_FIELD = "evaluation_scoring_config"


def evaluation_config_key(settings: Settings) -> str:
    return canonical_digest(
        [
            "evaluation-feedback-access-v4",
            settings.embedding_provider,
            settings.embedding_model_key,
            settings.embedding_version,
            settings.embedding_dimensions,
            model_service_key(settings.embedding_endpoint),
            settings.answer_provider,
            settings.answer_model_key,
            settings.answer_version,
            answer_configuration(settings),
            model_service_key(settings.answer_endpoint),
            settings.cloud_docs.worker_key()
            if settings.cloud_docs is not None
            else None,
        ]
    )


def scoring_configuration(settings: Settings) -> ScoringConfiguration | None:
    judge = settings.ragas_judge
    if judge is None:
        return None
    return ScoringConfiguration(
        ragas_version=RAGAS_VERSION,
        scoring_version=SCORING_VERSION,
        judge_model=judge.model,
        judge_version=judge.version,
        embedding_model=settings.embedding_model_key,
        embedding_version=settings.embedding_version,
        embedding_dimensions=settings.embedding_dimensions,
    )


def scoring_config_key(settings: Settings) -> str | None:
    judge = settings.ragas_judge
    config = scoring_configuration(settings)
    if judge is None or config is None:
        return None
    return canonical_digest(
        [
            "scoring-feedback-access-v4",
            config.model_dump(),
            CORRECTNESS_WEIGHTS,
            model_service_key(judge.base_url),
            settings.embedding_provider,
            model_service_key(settings.embedding_endpoint),
            settings.cloud_docs.worker_key()
            if settings.cloud_docs is not None
            else None,
        ]
    )


def scoring_worker_key(settings: Settings) -> str | None:
    if settings.ragas_judge is None or not settings.ragas_judge.token:
        return None
    try:
        ready = version("ragas") == RAGAS_VERSION and bool(version("openai"))
    except PackageNotFoundError:
        ready = False
    return scoring_config_key(settings) if ready else None


def compatible_scoring_job(key: str) -> ColumnElement[bool]:
    return (
        (Job.kind == KIND_SCORE_EVALUATION)
        & (Job.payload_json["evaluation_protocol"].astext == str(EVALUATION_PROTOCOL))
        & (Job.payload_json[SCORING_CONFIG_FIELD].astext == key)
    )


def compatible_evaluation_job(key: str) -> ColumnElement[bool]:
    return (
        (Job.kind == KIND_EVALUATE_DATASET)
        & (Job.payload_json["evaluation_protocol"].astext == str(EVALUATION_PROTOCOL))
        & (Job.payload_json["evaluation_config"].astext == key)
    )


def _matching_workers(
    key: str | ColumnElement[str],
    cutoff: datetime,
    now: datetime,
    *,
    scoring: bool = False,
) -> Select[str]:
    live = aliased(Job)
    live_lease = (
        select(live.id)
        .where(
            live.status == "running",
            live.payload_json["evaluation_protocol"].astext == str(EVALUATION_PROTOCOL),
            or_(
                (live.kind == KIND_EVALUATE_DATASET)
                & (
                    live.payload_json["evaluation_config"].astext
                    == WorkerHeartbeat.meta_json["evaluation_config"].astext
                ),
                (live.kind == KIND_SCORE_EVALUATION)
                & (
                    live.payload_json[SCORING_CONFIG_FIELD].astext
                    == WorkerHeartbeat.meta_json[SCORING_CONFIG_FIELD].astext
                ),
            ),
            live.worker_id == WorkerHeartbeat.worker_id,
            live.lease_expires_at > now,
        )
        .exists()
    )
    return select(WorkerHeartbeat.worker_id).where(
        WorkerHeartbeat.meta_json["role"].astext == "evaluation",
        WorkerHeartbeat.meta_json["evaluation_protocol"].astext
        == str(EVALUATION_PROTOCOL),
        WorkerHeartbeat.meta_json[
            SCORING_CONFIG_FIELD if scoring else "evaluation_config"
        ].astext
        == key,
        or_(WorkerHeartbeat.updated_at >= cutoff, live_lease),
    )


def evaluation_worker_ready(
    session: Session,
    key: str,
    stale_seconds: int,
    *,
    now: datetime | None = None,
    scoring: bool = False,
) -> bool:
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(seconds=stale_seconds)
    return (
        session.scalar(
            _matching_workers(key, cutoff, current, scoring=scoring).limit(1)
        )
        is not None
    )


def maintain_evaluation_queue(
    session: Session, settings: Settings, *, now: datetime | None = None
) -> None:
    """Inspect a bounded batch without delaying compatible queued work."""
    current = now or datetime.now(UTC)
    for scoring in (False, True):
        _maintain_pending(
            session, settings.worker_heartbeat_stale_seconds, current, scoring=scoring
        )


def _maintain_pending(
    session: Session, stale_seconds: int, current: datetime, *, scoring: bool
) -> None:
    run_type = EvaluationScoring if scoring else EvaluationRun
    config_field = SCORING_CONFIG_FIELD if scoring else "evaluation_config"
    kind = KIND_SCORE_EVALUATION if scoring else KIND_EVALUATE_DATASET
    failure_reason = (
        "scoring_worker_unavailable" if scoring else "evaluation_worker_unavailable"
    )
    cutoff = current - timedelta(seconds=stale_seconds)
    ready = (
        _matching_workers(
            Job.payload_json[config_field].astext, cutoff, current, scoring=scoring
        )
        .correlate(Job)
        .exists()
    )
    rows = session.execute(
        select(Job, run_type)
        .join(run_type, run_type.job_id == Job.id)
        .where(
            Job.kind == kind,
            Job.status == "pending",
            or_(Job.run_after.is_(None), Job.run_after <= current),
            or_(
                run_type.missing_worker_since.is_not(None),
                Job.payload_json["evaluation_protocol"].astext.is_distinct_from(
                    str(EVALUATION_PROTOCOL)
                ),
                ~ready,
            ),
        )
        .order_by(
            run_type.missing_worker_since.asc().nullsfirst(),
            Job.created_at,
            Job.id,
        )
        .limit(32)
        .with_for_update(of=Job, skip_locked=True)
    ).all()
    for job, run in rows:
        payload = job.payload_json or {}
        config_key = payload.get(config_field)
        available = (
            payload.get("evaluation_protocol") == EVALUATION_PROTOCOL
            and isinstance(config_key, str)
            and evaluation_worker_ready(
                session, config_key, stale_seconds, now=current, scoring=scoring
            )
        )
        if available:
            run.missing_worker_since = None
        elif run.missing_worker_since is None:
            run.missing_worker_since = current
        elif current - run.missing_worker_since >= timedelta(seconds=60):
            job.status = "failed"
            job.finished_at = current
            job.error_message = failure_reason
            job.result_json = {"failure_reason": failure_reason}
            job.run_after = None
            if isinstance(run, EvaluationRun):
                run.terminal_reason = failure_reason
            run.missing_worker_since = None
    if rows:
        session.flush()


def set_evaluation_terminal_reason(session: Session, job: Job, reason: str) -> None:
    if job.kind == KIND_EVALUATE_DATASET:
        session.execute(
            update(EvaluationRun)
            .where(EvaluationRun.job_id == job.id)
            .values(terminal_reason=reason, missing_worker_since=None)
        )
    elif job.kind == KIND_SCORE_EVALUATION:
        session.execute(
            update(EvaluationScoring)
            .where(EvaluationScoring.job_id == job.id)
            .values(missing_worker_since=None)
        )
