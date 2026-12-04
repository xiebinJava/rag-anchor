"""Execute a leased scoring job on its original, authorized evaluation inputs."""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session

from rag_anchor.admin.service import find_citation_chunk
from rag_anchor.api.exceptions import DocumentImportError, ResourceNotFoundError
from rag_anchor.config import Settings
from rag_anchor.db.models import EvaluationRunCase, EvaluationScoring
from rag_anchor.embeddings.provider import build_embedding_provider
from rag_anchor.evaluation.datasets import (
    Annotation,
    BoundDatasetCase,
    EvaluationAccess,
)
from rag_anchor.evaluation.runs import (
    AvailableEvaluationCase,
    RetrievalReceipt,
    RunState,
    load_run,
    probe_annotations,
    project_run,
    recheck_annotations,
)
from rag_anchor.evaluation.scoring_models import (
    CaseScores,
    ScoreSample,
    ScoringSourceUnavailable,
)
from rag_anchor.jobs.evaluation import scoring_config_key
from rag_anchor.jobs.lease import ExecutionContext, JobLeaseLost
from rag_anchor.jobs.runner import (
    JobCancelled,
    finalize_job_failure,
    finalize_job_success,
)

if TYPE_CHECKING:
    from rag_anchor.evaluation.ragas_scoring import RagasScorer


def _input(
    session: Session,
    access: EvaluationAccess,
    state: RunState,
    entry: tuple[EvaluationRunCase, BoundDatasetCase],
) -> ScoreSample | CaseScores:
    row, item = entry
    if item.expected_no_answer:
        return CaseScores.unavailable("not_applicable")
    snapshot = state.snapshot
    target_id = snapshot.corpus.knowledge_base_id
    receipt = RetrievalReceipt.model_validate(row.retrieval_json or {})
    target_ids = {hit.document_id for hit in receipt.hits}
    if item.has_detailed_evidence():
        target_ids.update(
            target.document_id for target in snapshot.targets_for(item.case_id)
        )
    refs: dict[str, set[Annotation]] = {
        target_id: {
            doc.annotation()
            for doc in snapshot.corpus.documents
            if doc.document_id in target_ids
        }
    }
    expected = refs.setdefault(snapshot.source_id, set())
    expected.update(item.access_refs())
    try:
        allowed = recheck_annotations(session, access, probe_annotations(access, refs))
    except (DocumentImportError, ResourceNotFoundError):
        return CaseScores.unavailable("source_unavailable")
    view = project_run(replace(state, cases=[entry]), allowed, set())
    case = view.cases[0]
    if not isinstance(case, AvailableEvaluationCase):
        return CaseScores.unavailable("source_unavailable")
    if (
        case.generation_status != "succeeded"
        or case.no_answer
        or not case.answer
        or not case.answer.strip()
        or not case.reference
        or not case.hits
    ):
        return CaseScores.unavailable("answer_unavailable")
    contexts: list[str] = []
    for hit in case.hits:
        resolved = find_citation_chunk(
            session, target_id, hit.document_id, hit.chunk_id
        )
        if resolved is None or resolved[0].revision_id != hit.revision_id:
            return CaseScores.unavailable("source_unavailable")
        contexts.append(resolved[0].text)
    return ScoreSample(case.user_input, case.answer, case.reference, tuple(contexts))


def _authorize_request(
    access: EvaluationAccess,
    lease: ExecutionContext,
    state: RunState,
    entry: tuple[EvaluationRunCase, BoundDatasetCase],
    sample: ScoreSample,
) -> None:
    lease.checkpoint()
    with lease.session_factory.begin() as session:
        if _input(session, access, state, entry) != sample:
            raise ScoringSourceUnavailable
    lease.checkpoint()


async def _run(
    access: EvaluationAccess, lease: ExecutionContext, scorer: RagasScorer
) -> None:
    with lease.session_factory() as session:
        batch = session.get(EvaluationScoring, lease.job_id)
        if batch is None or batch.config_key != scoring_config_key(access.settings):
            raise ValueError("scoring_configuration_changed")
        state = load_run(session, batch.run_id)
        if state.job.status != "succeeded":
            raise ValueError("scoring_run_unavailable")

    for entry in state.cases:
        lease.checkpoint()
        _, case = entry
        with lease.session_factory.begin() as session:
            batch = session.get(EvaluationScoring, lease.job_id)
            if batch is None:
                raise JobLeaseLost("scoring batch removed")
            raw = batch.scores_json.get(case.case_id)
            previous = CaseScores.model_validate(raw) if raw is not None else None
            if (
                previous is not None
                and previous.faithfulness.value is not None
                and previous.answer_correctness.value is not None
            ):
                continue
            sample = _input(session, access, state, entry)
        lease.checkpoint()
        if isinstance(sample, CaseScores):
            result = sample
        else:
            authorize = partial(_authorize_request, access, lease, state, entry, sample)
            try:
                result = await scorer.score(sample, previous, authorize=authorize)
            except ScoringSourceUnavailable:
                result = CaseScores.unavailable("source_unavailable")
        with lease.session_factory.begin() as session:
            if isinstance(sample, ScoreSample):
                current = _input(session, access, state, entry)
                if current != sample:
                    result = CaseScores.unavailable("source_unavailable")
            lease.lock_claim(session)
            batch = session.get(EvaluationScoring, lease.job_id)
            if batch is None:
                raise JobLeaseLost("scoring batch removed")
            batch.scores_json = {
                **batch.scores_json,
                case.case_id: result.keep_scored(previous).model_dump(mode="json"),
            }


async def _score(settings: Settings, lease: ExecutionContext) -> None:
    from rag_anchor.evaluation.ragas_scoring import RagasScorer

    judge = settings.ragas_judge
    if judge is None:
        raise ValueError("scoring_disabled")
    access = EvaluationAccess(lease.session_factory, settings)
    async with RagasScorer(judge, build_embedding_provider(settings)) as scorer:
        await _run(access, lease, scorer)


def execute_scoring(settings: Settings, lease: ExecutionContext) -> None:
    """Keep external calls outside transactions and fence result writes."""

    os.environ["RAGAS_DO_NOT_TRACK"] = "true"
    try:
        lease.checkpoint()
        asyncio.run(_score(settings, lease))
        with lease.session_factory.begin() as session:
            job = lease.lock_claim(session, allow_cancelled=True)
            finalize_job_success(session, job)
    except JobLeaseLost:
        return
    except Exception as exc:  # noqa: BLE001 - isolate scorer and sanitize upstream errors
        with lease.session_factory.begin() as session:
            try:
                job = lease.lock_claim(session, allow_cancelled=True)
            except JobLeaseLost:
                return
            error = (
                exc
                if isinstance(exc, JobCancelled)
                else RuntimeError("scoring_worker_error")
            )
            finalize_job_failure(session, job, error)
