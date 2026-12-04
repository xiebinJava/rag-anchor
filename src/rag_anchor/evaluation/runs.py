"""Create durable evaluation Jobs and read their authorized results."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from rag_anchor.api.exceptions import DocumentImportError, ResourceNotFoundError
from rag_anchor.db.models import (
    EvaluationDatasetVersion,
    EvaluationRun,
    EvaluationRunCase,
    Job,
)
from rag_anchor.evaluation.dataset_import import EvidenceRequirement
from rag_anchor.evaluation.datasets import (
    AccessProof,
    Annotation,
    BoundDatasetCase,
    EvaluationAccess,
)
from rag_anchor.evaluation.retrieval_strategy import RetrievalStrategy
from rag_anchor.evaluation.run_metrics import EvaluationMetrics, evaluation_metrics
from rag_anchor.evaluation.scoring import project_scoring
from rag_anchor.evaluation.scoring_models import (
    CaseScores,
    ScoringAction,
    ScoringSummary,
)
from rag_anchor.evaluation.snapshot import (
    EvaluationInput,
    EvaluationSnapshot,
    Identifier,
    lock_evaluation_sources,
    prepare_evaluation,
)
from rag_anchor.fingerprints import canonical_digest
from rag_anchor.jobs.evaluation import (
    EVALUATION_PROTOCOL,
    evaluation_config_key,
    evaluation_worker_ready,
)
from rag_anchor.jobs.models import KIND_EVALUATE_DATASET
from rag_anchor.providers.identity import ModelEvidence, ModelEvidenceCoverage

TERMINAL_JOB_STATES = frozenset({"succeeded", "failed", "cancelled"})
TERMINAL_STAGES = frozenset({"succeeded", "skipped", "failed", "unknown"})


class EvaluationSubmission(EvaluationInput):
    preflight_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    submission_key: Identifier


class EvaluationRunReceipt(BaseModel):
    run_id: str
    job_id: str


class EvaluationHit(BaseModel):
    chunk_id: str
    document_id: str
    revision_id: str
    rank: int
    score: float


class RetrievedEvidence(BaseModel):
    rank: int | None = None
    candidate_rank: int | None = None
    chunk_ids: list[str] = Field(default_factory=list[str])
    anchors_by_chunk: dict[str, int] = Field(default_factory=dict)


class RetrievalReceipt(BaseModel):
    index_id: str | None = None
    snapshot_digest: str | None = None
    model_evidence: ModelEvidence | None = None
    hits: list[EvaluationHit] = Field(default_factory=list[EvaluationHit])
    document_rank: int | None = None
    evidence_rank: int | None = None
    required_evidence: list[RetrievedEvidence] = Field(
        default_factory=list[RetrievedEvidence]
    )
    retrieval_query_count: int | None = None
    latency_ms: float | None = None
    error: str | None = None


class GenerationReceipt(BaseModel):
    model_evidence: ModelEvidence | None = None
    answer: str | None = None
    no_answer: bool | None = None
    citation_chunk_ids: list[str] = Field(default_factory=list)
    citation_status: str = "unavailable"
    latency_ms: float | None = None
    error: str | None = None


class PublishedDocumentData(BaseModel):
    document_id: str
    revision_id: str
    title: str
    content_hash: str
    chunk_config_hash: str
    chunk_count: int


class EvaluationRunData(EvaluationRunReceipt):
    status: str
    terminal_reason: str | None
    cancellation_requested: bool
    waiting_reason: str | None
    dataset_id: str
    dataset_name: str
    dataset_version_id: str
    dataset_version_number: int
    knowledge_base_id: str
    knowledge_base_name: str
    index_id: str
    top_k: int
    candidate_k: int
    retrieval_strategy: RetrievalStrategy = "direct"
    embedding_model: str
    embedding_dimensions: int
    answer_model: str
    answer_version: str
    embedding_version: str
    embedding_build_evidence: ModelEvidenceCoverage
    created_at: datetime
    finished_at: datetime | None
    case_count: int
    completed_count: int
    execution_error_count: int
    restricted_count: int
    recall_eligible: bool
    answer_eligible: bool
    metrics: EvaluationMetrics
    manifest: list[PublishedDocumentData]
    manifest_restricted_count: int
    scoring: ScoringSummary | None = None
    scoring_enabled: bool = False
    scoring_action: ScoringAction | None = None


class RequiredEvidenceResult(EvidenceRequirement):
    rank: int | None = None
    candidate_rank: int | None = None
    chunk_id: str | None = None
    cited: bool | None = None
    matched_anchor: str | None = None


class AvailableEvaluationCase(BaseModel):
    case_id: str
    status: str = "available"
    user_input: str
    reference: str | None
    expected_no_answer: bool
    document_ids: list[str] | None = None
    expected_document: str | None
    evidence_anchor: str | None
    retrieval_status: str
    generation_status: str
    document_rank: int | None
    evidence_rank: int | None
    required_evidence: list[RequiredEvidenceResult] = Field(
        default_factory=list[RequiredEvidenceResult]
    )
    hits: list[EvaluationHit]
    answer: str | None
    no_answer: bool | None
    citation_chunk_ids: list[str]
    citation_status: str
    retrieval_ms: float | None
    retrieval_query_count: int | None = None
    generation_ms: float | None
    retrieval_error: str | None
    embedding_evidence: ModelEvidence | None
    answer_evidence: ModelEvidence | None
    generation_error: str | None
    scoring: CaseScores | None = None


class RestrictedEvaluationCase(BaseModel):
    case_id: str
    status: str = "restricted"
    retrieval_status: str
    generation_status: str
    reason: str = "source_unavailable"


@dataclass(frozen=True, slots=True)
class RunState:
    run: EvaluationRun
    job: Job
    snapshot: EvaluationSnapshot
    cases: list[tuple[EvaluationRunCase, BoundDatasetCase]]


def submit_evaluation(
    session: Session,
    access: EvaluationAccess,
    admin_id: str,
    submission: EvaluationSubmission,
    trace_id: str,
) -> EvaluationRunReceipt:
    payload = submission.model_dump(mode="json", exclude={"submission_key"})
    if submission.retrieval_strategy == "direct":
        payload.pop("retrieval_strategy")
    digest = canonical_digest(payload)
    lock_key = int(
        canonical_digest(["evaluation", admin_id, submission.submission_key])[:16], 16
    )
    session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key - (1 << 63)}
    )
    existing = session.scalar(
        select(EvaluationRun).where(
            EvaluationRun.created_by_admin_id == admin_id,
            EvaluationRun.submission_key == submission.submission_key,
        )
    )
    if existing is not None:
        if existing.request_digest != digest:
            raise DocumentImportError("evaluation_submission_conflict", 409)
        snap = EvaluationSnapshot.model_validate(existing.snapshot_json)
        lock_evaluation_sources(
            session, access, snap.source_id, snap.corpus.knowledge_base_id
        )
        return EvaluationRunReceipt(run_id=existing.id, job_id=existing.job_id)
    if not access.settings.evaluation_enabled:
        raise DocumentImportError("evaluation_submissions_disabled", 409)
    inputs = EvaluationInput.model_validate(submission.model_dump())
    prepared = prepare_evaluation(session, access, inputs)
    snapshot = prepared.snapshot
    if snapshot.digest() != submission.preflight_digest:
        raise DocumentImportError("evaluation_snapshot_changed", 409)
    key = evaluation_config_key(access.settings)
    if not evaluation_worker_ready(
        session, key, access.settings.worker_heartbeat_stale_seconds
    ):
        raise DocumentImportError("evaluation_worker_unavailable", 503)
    run_id, job_id = uuid4().hex, uuid4().hex
    session.add(
        Job(
            id=job_id,
            kind=KIND_EVALUATE_DATASET,
            status="pending",
            knowledge_base_id=inputs.knowledge_base_id,
            created_by_admin_id=admin_id,
            max_attempts=access.settings.job_max_attempts,
            payload_json={
                "evaluation_protocol": EVALUATION_PROTOCOL,
                "evaluation_config": key,
                "run_id": run_id,
                "trace_id": trace_id,
            },
        )
    )
    session.flush()
    session.add(
        EvaluationRun(
            id=run_id,
            job_id=job_id,
            dataset_version_id=inputs.dataset_version_id,
            created_by_admin_id=admin_id,
            submission_key=submission.submission_key,
            request_digest=digest,
            snapshot_json=snapshot.model_dump(mode="json"),
        )
    )
    session.flush()
    session.add_all(
        [
            EvaluationRunCase(run_id=run_id, case_id=case.case_id, position=position)
            for position, case in enumerate(prepared.cases)
        ]
    )
    session.commit()
    return EvaluationRunReceipt(run_id=run_id, job_id=job_id)


def load_run(session: Session, run_id: str, *, lock_job: bool = False) -> RunState:
    row = session.get(EvaluationRun, run_id)
    if row is None:
        raise ResourceNotFoundError("evaluation run not found")
    job = session.get(
        Job,
        row.job_id,
        with_for_update={"read": True} if lock_job else None,
        populate_existing=lock_job,
    )
    if lock_job:
        session.refresh(row)
    version = session.get(EvaluationDatasetVersion, row.dataset_version_id)
    assert job is not None and version is not None
    cases = {
        case.case_id: case
        for case in map(BoundDatasetCase.model_validate, version.cases_json)
    }
    return RunState(
        row,
        job,
        EvaluationSnapshot.model_validate(row.snapshot_json),
        [
            (result, cases[result.case_id])
            for result in session.scalars(
                select(EvaluationRunCase)
                .where(EvaluationRunCase.run_id == run_id)
                .order_by(EvaluationRunCase.position)
                .execution_options(populate_existing=lock_job)
            )
        ],
    )


def probe_annotations(
    access: EvaluationAccess,
    refs: dict[str, set[Annotation]],
    *,
    changes: set[Annotation] | None = None,
) -> dict[str, dict[Annotation, AccessProof]]:
    allowed: dict[str, dict[Annotation, AccessProof]] = {}
    with access.session_factory() as snapshot:
        snapshot.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        for kb_id, annotations in refs.items():
            _, scope = access.source(snapshot, kb_id)
            allowed[kb_id] = {
                ref: proof
                for ref in annotations
                if (proof := access.proof(snapshot, kb_id, ref, scope)) is not None
            }
    for proofs in allowed.values():
        for ref, proof in list(proofs.items()):
            try:
                access.probe(ref, proof)
            except DocumentImportError as exc:
                if exc.status not in {403, 409}:
                    raise
                if exc.status == 409 and changes is not None:
                    changes.add(ref)
                del proofs[ref]
    return allowed


def recheck_annotations(
    session: Session,
    access: EvaluationAccess,
    allowed: dict[str, dict[Annotation, AccessProof]],
) -> dict[str, set[Annotation]]:
    scopes = {
        kb_id: access.source(session, kb_id, lock=True)[1] for kb_id in sorted(allowed)
    }
    return {
        kb_id: {
            ref
            for ref, proof in proofs.items()
            if access.proof(session, kb_id, ref, scopes[kb_id]) == proof
        }
        for kb_id, proofs in allowed.items()
    }


@dataclass(frozen=True, slots=True)
class VisibleRun:
    state: RunState
    cases: list[AvailableEvaluationCase | RestrictedEvaluationCase]
    visible_document_ids: set[str]
    changed_evidence: set[tuple[str, str]]
    scoring: ScoringSummary | None = None
    scoring_enabled: bool = False
    scoring_action: ScoringAction | None = None

    def summary(self) -> EvaluationRunData:
        snapshot, job = self.state.snapshot, self.state.job
        recall_eligible = (
            job.status == "succeeded"
            and len(self.visible_document_ids) == len(snapshot.corpus.documents)
            and all(
                isinstance(row, AvailableEvaluationCase)
                and row.retrieval_status == "succeeded"
                for row in self.cases
            )
        )
        answer_eligible = recall_eligible and all(
            isinstance(row, AvailableEvaluationCase) and row.no_answer is not None
            for row in self.cases
        )
        return EvaluationRunData(
            run_id=self.state.run.id,
            job_id=job.id,
            status=job.status,
            terminal_reason=self.state.run.terminal_reason,
            cancellation_requested=job.cancel_requested_at is not None,
            waiting_reason=(
                "waiting_for_compatible_worker"
                if job.status == "pending"
                and self.state.run.missing_worker_since is not None
                else None
            ),
            dataset_id=snapshot.inputs.dataset_id,
            dataset_name=snapshot.dataset_name,
            dataset_version_id=snapshot.inputs.dataset_version_id,
            dataset_version_number=snapshot.dataset_version_number,
            knowledge_base_id=snapshot.corpus.knowledge_base_id,
            knowledge_base_name=snapshot.corpus.name,
            index_id=snapshot.corpus.index_id,
            top_k=snapshot.inputs.top_k,
            candidate_k=snapshot.inputs.candidate_k,
            retrieval_strategy=snapshot.inputs.retrieval_strategy,
            embedding_model=snapshot.corpus.embedding_model,
            embedding_dimensions=snapshot.corpus.dimensions,
            answer_model=snapshot.answer_model,
            answer_version=snapshot.answer_version,
            embedding_version=snapshot.corpus.embedding_version,
            embedding_build_evidence=snapshot.corpus.embedding_build_evidence,
            created_at=self.state.run.created_at,
            finished_at=job.finished_at,
            scoring=self.scoring,
            scoring_enabled=self.scoring_enabled,
            scoring_action=self.scoring_action,
            case_count=len(self.cases),
            completed_count=sum(
                row.retrieval_status in TERMINAL_STAGES
                and row.generation_status in TERMINAL_STAGES
                for row in self.cases
            ),
            execution_error_count=sum(
                "failed" in (row.retrieval_status, row.generation_status)
                or "unknown" in (row.retrieval_status, row.generation_status)
                for row in self.cases
                if isinstance(row, AvailableEvaluationCase)
            ),
            metrics=evaluation_metrics(
                [row for row in self.cases if isinstance(row, AvailableEvaluationCase)]
            ),
            manifest=[
                PublishedDocumentData(
                    document_id=doc.document_id,
                    revision_id=doc.revision_id,
                    title=doc.title,
                    content_hash=doc.content_hash,
                    chunk_config_hash=doc.chunk_config_hash,
                    chunk_count=len(doc.chunk_ids),
                )
                for doc in snapshot.corpus.documents
                if doc.document_id in self.visible_document_ids
            ],
            manifest_restricted_count=len(snapshot.corpus.documents)
            - len(self.visible_document_ids),
            recall_eligible=recall_eligible,
            answer_eligible=answer_eligible,
            restricted_count=sum(
                isinstance(row, RestrictedEvaluationCase) for row in self.cases
            ),
        )


def visible_run(session: Session, access: EvaluationAccess, run_id: str) -> VisibleRun:
    return visible_runs(session, access, [run_id])[run_id]


def visible_runs(
    session: Session, access: EvaluationAccess, run_ids: list[str]
) -> dict[str, VisibleRun]:
    if not run_ids:
        return {}
    runs = [load_run(session, run_id) for run_id in sorted(set(run_ids))]
    refs: dict[str, set[Annotation]] = {}
    for state in runs:
        snapshot = state.snapshot
        refs.setdefault(snapshot.corpus.knowledge_base_id, set()).update(
            doc.annotation() for doc in snapshot.corpus.documents
        )
        refs.setdefault(snapshot.source_id, set()).update(
            ref for _, item in state.cases for ref in item.access_refs()
        )
    changes: set[Annotation] = set()
    proofs = probe_annotations(access, refs, changes=changes)
    allowed = recheck_annotations(session, access, proofs)
    for kb_id, previously_allowed in proofs.items():
        changes.update(previously_allowed.keys() - allowed[kb_id])
    return {
        row.run.id: project_scoring(
            session,
            access.settings,
            project_run(load_run(session, row.run.id, lock_job=True), allowed, changes),
        )
        for row in sorted(runs, key=lambda item: item.job.id)
    }


def project_run(
    state: RunState, allowed: dict[str, set[Annotation]], changes: set[Annotation]
) -> VisibleRun:
    snapshot = state.snapshot
    source, target = snapshot.source_id, snapshot.corpus.knowledge_base_id
    manifest = {doc.document_id: doc.annotation() for doc in snapshot.corpus.documents}
    visible_documents = {
        doc_id for doc_id, ref in manifest.items() if ref in allowed[target]
    }
    changed_evidence: set[tuple[str, str]] = set()
    terminal = state.job.status in TERMINAL_JOB_STATES
    projected: list[AvailableEvaluationCase | RestrictedEvaluationCase] = []
    for result, item in state.cases:
        retrieval = RetrievalReceipt.model_validate(result.retrieval_json or {})
        retrieval_status = _visible_stage(result.retrieval_status, terminal)
        generation_status = _visible_stage(result.generation_status, terminal)
        refs = set(item.access_refs())
        target_ids = {hit.document_id for hit in retrieval.hits}
        if item.has_detailed_evidence():
            target_ids.update(
                binding.document_id for binding in snapshot.targets_for(item.case_id)
            )
        if refs - allowed[source] or target_ids - visible_documents:
            if refs & changes or any(
                manifest.get(doc_id) in changes for doc_id in target_ids
            ):
                changed_evidence.update(
                    (item.case_id, hit.chunk_id) for hit in retrieval.hits
                )
            projected.append(
                RestrictedEvaluationCase(
                    case_id=item.case_id,
                    retrieval_status=retrieval_status,
                    generation_status=generation_status,
                )
            )
            continue
        generation = GenerationReceipt.model_validate(result.generation_json or {})
        projected.append(
            AvailableEvaluationCase(
                case_id=item.case_id,
                user_input=item.user_input,
                reference=item.reference,
                expected_document=item.expected_document,
                evidence_anchor=item.evidence_anchor,
                expected_no_answer=item.expected_no_answer,
                document_ids=list(item.document_ids) if item.document_ids else None,
                retrieval_status=retrieval_status,
                generation_status=generation_status,
                document_rank=retrieval.document_rank,
                evidence_rank=retrieval.evidence_rank,
                required_evidence=_required_results(item, retrieval, generation),
                hits=retrieval.hits,
                answer=generation.answer,
                no_answer=generation.no_answer,
                citation_chunk_ids=generation.citation_chunk_ids,
                citation_status=generation.citation_status,
                retrieval_ms=retrieval.latency_ms,
                retrieval_query_count=retrieval.retrieval_query_count,
                generation_ms=generation.latency_ms,
                retrieval_error=retrieval.error,
                generation_error=generation.error,
                embedding_evidence=retrieval.model_evidence,
                answer_evidence=generation.model_evidence,
            )
        )
    return VisibleRun(state, projected, visible_documents, changed_evidence)


def _required_results(
    item: BoundDatasetCase, retrieval: RetrievalReceipt, generation: GenerationReceipt
) -> list[RequiredEvidenceResult]:
    if not item.has_detailed_evidence():
        return []
    requirements = item.requirements()
    matches = retrieval.required_evidence or [RetrievedEvidence() for _ in requirements]
    citations = set(generation.citation_chunk_ids)
    known = generation.no_answer is not None or generation.citation_status == "failed"
    results: list[RequiredEvidenceResult] = []
    for requirement, match in zip(requirements, matches, strict=True):
        chunk_id = next(iter(match.chunk_ids), None)
        cited_chunks = citations.intersection(match.chunk_ids)
        if requirement.equivalent_anchors and cited_chunks:
            chunk_id = next(chunk for chunk in match.chunk_ids if chunk in cited_chunks)
        position = match.anchors_by_chunk.get(chunk_id) if chunk_id else None
        results.append(
            RequiredEvidenceResult(
                **requirement.model_dump(),
                rank=match.rank,
                candidate_rank=match.candidate_rank,
                chunk_id=chunk_id,
                cited=bool(cited_chunks) if known else None,
                matched_anchor=requirement.anchors()[position]
                if position is not None
                else None,
            )
        )
    return results


def _visible_stage(status: str, terminal: bool) -> str:
    if terminal and status == "started":
        return "unknown"
    if terminal and status == "pending":
        return "not_run"
    return status
