"""Execute an evaluation with separately committed, fenced model stages."""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from time import perf_counter
from typing import Literal
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.api.exceptions import (
    DocumentImportError,
    IndexNotReadyError,
    IndexUnavailableError,
)
from rag_anchor.config import Settings
from rag_anchor.db.models import Chunk, EvaluationRun, EvaluationRunCase
from rag_anchor.db.repositories import lock_knowledge_base
from rag_anchor.embeddings.provider import EmbeddingProviderError
from rag_anchor.evaluation.dataset_import import normalize_evidence
from rag_anchor.evaluation.datasets import (
    Annotation,
    BoundDatasetCase,
    EvaluationAccess,
    scoped_document_annotations,
)
from rag_anchor.evaluation.retrieval_strategy import (
    DifferentRetrievalSnapshot,
    retrieve_for_evaluation,
)
from rag_anchor.evaluation.retriever_signature import (
    EVALUATION_RETRIEVER_VERSION,
    SCOPED_EVALUATION_RETRIEVER_VERSION,
)
from rag_anchor.evaluation.runs import (
    EvaluationHit,
    GenerationReceipt,
    RetrievalReceipt,
    RetrievedEvidence,
    load_run,
    probe_annotations,
    recheck_annotations,
)
from rag_anchor.evaluation.snapshot import (
    EQUIVALENT_EVIDENCE_SCORING_VERSION,
    EVALUATION_SCORING_VERSION,
    MULTI_EVIDENCE_SCORING_VERSION,
    published_corpus,
)
from rag_anchor.generation.citations import CitationValidationError
from rag_anchor.generation.grounding import assert_publishable, ground_answer
from rag_anchor.generation.provider import (
    AnswerProviderError,
    answer_configuration,
    build_answer_generator,
)
from rag_anchor.jobs.evaluation import (
    evaluation_config_key,
    set_evaluation_terminal_reason,
)
from rag_anchor.jobs.lease import ExecutionContext, JobLeaseLost
from rag_anchor.jobs.runner import (
    JobCancelled,
    mark_job_cancelled,
    mark_job_failed,
    mark_job_succeeded,
)
from rag_anchor.observability.trace import log_extra
from rag_anchor.providers.identity import ModelEvidence, evidence_coverage
from rag_anchor.rag.db_retrieval import build_default_pg_retriever
from rag_anchor.rag.models import Chunk as EvidenceChunk
from rag_anchor.rag.models import RetrievedChunk
from rag_anchor.rag.retrieval_models import RetrievalRequest

Stage = Literal["retrieval", "generation"]
logger = logging.getLogger("rag_anchor.evaluation")


def _complete_rank(ranks: list[int | None]) -> int | None:
    known = [rank for rank in ranks if rank is not None]
    return max(known) if known and len(known) == len(ranks) else None


def _stage_error_counts(rows: Sequence[EvaluationRunCase]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for row in rows:
        for stage, status, receipt in (
            ("retrieval", row.retrieval_status, row.retrieval_json),
            ("generation", row.generation_status, row.generation_json),
        ):
            if status not in {"failed", "unknown"}:
                continue
            code = (receipt or {}).get("error")
            if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
                counts[code] += 1
            else:
                counts[f"{stage}_{status}"] += 1
    return dict(counts)


class SnapshotChanged(Exception):
    """A persisted evaluation scope no longer matches the active data."""

    def __init__(self, reason: str = "evaluation_snapshot_changed") -> None:
        super().__init__(reason)
        self.reason = reason


class EvaluationExecution:
    def __init__(
        self, settings: Settings, lease: ExecutionContext, run_id: str
    ) -> None:
        self.settings = settings
        self.lease = lease
        self.access = EvaluationAccess(lease.session_factory, settings)
        self.run_id = run_id
        with lease.session_factory() as session:
            state = load_run(session, run_id)
            if state.job.id != lease.job_id:
                raise SnapshotChanged()
            self.snapshot = state.snapshot
            self.cases = [case for _, case in state.cases]
        self.snapshot_digest = self.snapshot.digest()
        self.manifest = {doc.document_id: doc for doc in self.snapshot.corpus.documents}
        self.retriever = build_default_pg_retriever(
            settings=settings, session_factory=lease.session_factory
        )
        self.generator = build_answer_generator(settings)

    def run(self) -> None:
        self.recover()
        for case in self.cases:
            self.lease.checkpoint()
            self.evaluate(case)
        self.finish()

    def recover(self) -> None:
        with self.lease.session_factory.begin() as session:
            self.lease.lock_claim(session)
            for row in session.scalars(
                select(EvaluationRunCase).where(EvaluationRunCase.run_id == self.run_id)
            ):
                if row.retrieval_status == "started":
                    row.retrieval_status = "unknown"
                    row.generation_status = "skipped"
                if row.generation_status == "started":
                    row.generation_status = "unknown"

    def check_scope(self, session: Session) -> str:
        snapshot = self.snapshot
        required_ids = {
            doc_id for case in self.cases for doc_id in (case.document_ids or ())
        }
        retrieval_version = (
            SCOPED_EVALUATION_RETRIEVER_VERSION
            if required_ids
            else EVALUATION_RETRIEVER_VERSION
        )
        if (
            evaluation_config_key(self.settings) != snapshot.worker_config
            or answer_configuration(self.settings) != snapshot.answer_configuration
            or snapshot.scoring_version
            not in {
                EVALUATION_SCORING_VERSION,
                MULTI_EVIDENCE_SCORING_VERSION,
                EQUIVALENT_EVIDENCE_SCORING_VERSION,
            }
            or snapshot.retrieval_version != retrieval_version
        ):
            raise SnapshotChanged()
        source_kb, source_scope = self.access.source(session, snapshot.source_id)
        try:
            scoped_document_annotations(session, source_kb, required_ids)
        except DocumentImportError as exc:
            raise SnapshotChanged(exc.reason) from None
        source_key = source_scope.key if source_scope is not None else None
        if source_key != snapshot.source_scope:
            raise SnapshotChanged()
        if (
            published_corpus(session, self.access, snapshot.corpus.knowledge_base_id)
            != snapshot.corpus
        ):
            raise SnapshotChanged()
        for case in self.cases:
            for annotation, target in zip(
                case.annotation_refs(), snapshot.targets_for(case.case_id), strict=True
            ):
                if (
                    self.access.proof(
                        session, snapshot.source_id, annotation, source_scope
                    )
                    != target.source_access
                ):
                    raise SnapshotChanged()

        return self.snapshot_digest

    @contextmanager
    def transaction(
        self, case: BoundDatasetCase, hits: list[EvaluationHit]
    ) -> Generator[Session]:
        snapshot = self.snapshot
        source, target = snapshot.source_id, snapshot.corpus.knowledge_base_id
        refs: dict[str, set[Annotation]] = {
            target: {self.manifest[hit.document_id].annotation() for hit in hits}
        }
        refs.setdefault(source, set())
        refs[source].update(case.access_refs())
        probed = probe_annotations(self.access, refs)
        with self.lease.session_factory.begin() as session:
            visible = recheck_annotations(session, self.access, probed)
            self.check_scope(session)
            if any(
                visible[kb_id] != annotations for kb_id, annotations in refs.items()
            ):
                raise SnapshotChanged()
            self.lease.lock_claim(session)
            yield session

    def case_row(self, session: Session, case: BoundDatasetCase) -> EvaluationRunCase:
        row = session.get(EvaluationRunCase, (self.run_id, case.case_id))
        assert row is not None
        return row

    def evaluate(self, case: BoundDatasetCase) -> None:
        with self.lease.session_factory() as session:
            row = self.case_row(session, case)
            recall = RetrievalReceipt.model_validate(row.retrieval_json or {})
            should_retrieve = row.retrieval_status == "pending"
            should_generate = row.generation_status == "pending"
        if should_retrieve:
            recall = self.retrieve(case)
        if should_generate and recall.index_id is not None:
            self.generate(case, recall)

    def start_stage(
        self, session: Session, case: BoundDatasetCase, stage: Stage
    ) -> str:
        row = self.case_row(session, case)
        key = uuid4().hex
        if stage == "retrieval" and row.retrieval_status == "pending":
            row.retrieval_status = "started"
            row.retrieval_execution_id = key
        elif stage == "generation" and row.generation_status == "pending":
            row.generation_status = "started"
            row.generation_execution_id = key
        else:
            raise JobLeaseLost("evaluation stage is no longer pending")
        return key

    def retrieve(self, case: BoundDatasetCase) -> RetrievalReceipt:
        with self.transaction(case, []) as session:
            key = self.start_stage(session, case, "retrieval")
        self.lease.checkpoint()
        inputs = self.snapshot.inputs
        started = perf_counter()
        model_evidence: tuple[ModelEvidence | None, ...] = ()
        try:
            result, model_evidence = retrieve_for_evaluation(
                self.retriever,
                RetrievalRequest(
                    question=case.user_input,
                    knowledge_base_id=inputs.knowledge_base_id,
                    top_k=inputs.top_k,
                    candidate_k=inputs.candidate_k,
                    document_ids=case.document_ids or (),
                ),
                inputs.retrieval_strategy,
                check_snapshot=self.check_scope,
                checkpoint=self.lease.checkpoint,
            )
        except DocumentImportError as exc:
            if exc.reason == "document_scope_unavailable":
                raise SnapshotChanged("evaluation_document_scope_unavailable") from None
            raise SnapshotChanged() from None
        except (
            DifferentRetrievalSnapshot,
            IndexNotReadyError,
            IndexUnavailableError,
        ):
            raise SnapshotChanged() from None
        except EmbeddingProviderError as exc:
            receipt = RetrievalReceipt(
                error="embedding_failed", model_evidence=exc.model_evidence
            )
        else:
            if (
                result.index_id != self.snapshot.corpus.index_id
                or result.snapshot_digest != self.snapshot_digest
            ):
                raise SnapshotChanged()
            identity = evidence_coverage(model_evidence)
            if identity.status == "conflict":
                raise SnapshotChanged("evaluation_model_changed")
            targets = self.snapshot.targets_for(case.case_id)
            rules = [
                (
                    target.document_id,
                    tuple(map(normalize_evidence, requirement.anchors())),
                )
                for target, requirement in zip(
                    targets, case.requirements(), strict=True
                )
            ]
            matches = [RetrievedEvidence() for _ in rules]
            document_ranks: dict[str, int] = {}
            receipt = RetrievalReceipt(
                index_id=result.index_id,
                snapshot_digest=result.snapshot_digest,
                model_evidence=identity.identity,
                retrieval_query_count=len(model_evidence),
                latency_ms=(perf_counter() - started) * 1000,
            )
            for rank, item in enumerate(() if result.no_match else result.items, 1):
                chunk = item.chunk
                document = self.manifest.get(chunk.document_id)
                if (
                    document is None
                    or (
                        case.document_ids and chunk.document_id not in case.document_ids
                    )
                    or chunk.revision_id != document.revision_id
                    or chunk.chunk_id not in document.chunk_ids
                ):
                    raise SnapshotChanged()
                receipt.hits.append(
                    EvaluationHit(
                        chunk_id=chunk.chunk_id,
                        document_id=chunk.document_id,
                        revision_id=chunk.revision_id,
                        rank=rank,
                        score=item.score,
                    )
                )
                document_ranks.setdefault(chunk.document_id, rank)
                normalized = normalize_evidence(chunk.text)
                for (document_id, anchors), match in zip(rules, matches, strict=True):
                    if chunk.document_id != document_id:
                        continue
                    position = next(
                        (
                            index
                            for index, anchor in enumerate(anchors)
                            if anchor in normalized
                        ),
                        None,
                    )
                    if position is not None:
                        if match.rank is None:
                            match.rank = rank
                        match.chunk_ids.append(chunk.chunk_id)
                        if len(anchors) > 1:
                            match.anchors_by_chunk[chunk.chunk_id] = position
            receipt.document_rank = _complete_rank(
                [document_ranks.get(target.document_id) for target in targets]
            )
            receipt.evidence_rank = _complete_rank([match.rank for match in matches])
            if case.has_detailed_evidence():
                for rank, item in enumerate(result.candidates, 1):
                    chunk = item.chunk
                    normalized = normalize_evidence(chunk.text)
                    for (document_id, anchors), match in zip(
                        rules, matches, strict=True
                    ):
                        if (
                            match.candidate_rank is None
                            and chunk.document_id == document_id
                            and any(anchor in normalized for anchor in anchors)
                        ):
                            document = self.manifest[document_id]
                            if (
                                chunk.revision_id != document.revision_id
                                or chunk.chunk_id not in document.chunk_ids
                            ):
                                raise SnapshotChanged()
                            match.candidate_rank = rank
                receipt.required_evidence = matches

        with self.transaction(case, receipt.hits) as session:
            row = self.case_row(session, case)
            if row.retrieval_execution_id != key or row.retrieval_status != "started":
                raise JobLeaseLost("retrieval execution changed")
            for observed in model_evidence or (receipt.model_evidence,):
                self.check_model_evidence(session, "retrieval", observed)
            row.retrieval_json = receipt.model_dump(mode="json")
            row.retrieval_status = "failed" if receipt.error else "succeeded"
            if receipt.error:
                row.generation_status = "skipped"
        return receipt

    def evidence(
        self, session: Session, hits: list[EvaluationHit]
    ) -> tuple[RetrievedChunk, ...]:
        chunks = {
            row.id: row
            for row in session.scalars(
                select(Chunk).where(Chunk.id.in_([hit.chunk_id for hit in hits]))
            )
        }
        result: list[RetrievedChunk] = []
        for hit in hits:
            chunk = chunks.get(hit.chunk_id)
            doc = self.manifest[hit.document_id]
            if chunk is None or chunk.revision_id != hit.revision_id:
                raise SnapshotChanged()
            result.append(
                RetrievedChunk(
                    EvidenceChunk(
                        chunk_id=chunk.id,
                        document_id=doc.document_id,
                        title=doc.title,
                        source_url=doc.source_url,
                        text=chunk.text,
                        position=chunk.position,
                        revision_id=chunk.revision_id,
                    ),
                    hit.score,
                )
            )
        return tuple(result)

    def generate(self, case: BoundDatasetCase, recall: RetrievalReceipt) -> None:
        with self.transaction(case, recall.hits) as session:
            if not recall.hits:
                row = self.case_row(session, case)
                row.generation_status = "skipped"
                row.generation_json = GenerationReceipt(
                    no_answer=True,
                    citation_status="not_applicable",
                    latency_ms=recall.latency_ms,
                ).model_dump(mode="json")
                return
            evidence = self.evidence(session, recall.hits)
            key = self.start_stage(session, case, "generation")
        self.lease.checkpoint()
        started = perf_counter()
        try:
            answer = assert_publishable(
                ground_answer(self.generator, case.user_input, evidence)
            )
        except CitationValidationError:
            receipt = GenerationReceipt(
                error="invalid_citation", citation_status="failed"
            )
        except AnswerProviderError as exc:
            receipt = GenerationReceipt(
                error=exc.reason,
                citation_status="failed"
                if exc.reason == "invalid_citation"
                else "unavailable",
                model_evidence=exc.model_evidence,
            )
        else:
            receipt = GenerationReceipt(
                model_evidence=answer.model_evidence,
                answer=answer.answer,
                no_answer=answer.no_answer,
                citation_chunk_ids=[
                    item.chunk.chunk_id for item in answer.cited_chunks
                ],
                citation_status="not_applicable" if answer.no_answer else "passed",
                latency_ms=(recall.latency_ms or 0) + (perf_counter() - started) * 1000,
            )
        with self.transaction(case, recall.hits) as session:
            row = self.case_row(session, case)
            if row.generation_execution_id != key or row.generation_status != "started":
                raise JobLeaseLost("generation execution changed")
            self.check_model_evidence(session, "generation", receipt.model_evidence)
            row.generation_status = "failed" if receipt.error else "succeeded"
            row.generation_json = receipt.model_dump(mode="json")

    def check_model_evidence(
        self, session: Session, stage: Stage, observed: ModelEvidence | None
    ) -> None:
        if observed is None:
            return
        if stage == "retrieval":
            built = self.snapshot.corpus.embedding_build_evidence.identity
            if built is not None and built != observed:
                raise SnapshotChanged("evaluation_embedding_identity_mismatch")
        column = (
            EvaluationRunCase.retrieval_json
            if stage == "retrieval"
            else EvaluationRunCase.generation_json
        )
        other = session.scalar(
            select(EvaluationRunCase.case_id)
            .where(
                EvaluationRunCase.run_id == self.run_id,
                column["model_evidence"]["fingerprint"].astext != observed.fingerprint,
            )
            .limit(1)
        )
        if other is not None:
            raise SnapshotChanged("evaluation_model_changed")

    def finish(self, reason: str | None = None) -> None:
        snapshot = self.snapshot
        source, target = snapshot.source_id, snapshot.corpus.knowledge_base_id
        refs: dict[str, set[Annotation]] = {
            target: {doc.annotation() for doc in snapshot.corpus.documents}
        }
        refs.setdefault(source, set()).update(
            ref for case in self.cases for ref in case.access_refs()
        )
        proofs = None
        if reason is None:
            try:
                proofs = probe_annotations(self.access, refs)
            except DocumentImportError:
                reason = "evaluation_snapshot_changed"
        partial_outcome: dict[str, object] | None = None
        with self.lease.session_factory.begin() as session:
            for kb_id in sorted({source, target}):
                lock_knowledge_base(session, kb_id)
            if proofs is not None:
                try:
                    visible = recheck_annotations(session, self.access, proofs)
                    self.check_scope(session)
                    if visible != refs:
                        raise SnapshotChanged()
                except SnapshotChanged as exc:
                    reason = exc.reason
                except DocumentImportError:
                    reason = "evaluation_snapshot_changed"
            job = self.lease.lock_claim(session, allow_cancelled=True)
            run = session.get(EvaluationRun, self.run_id)
            assert run is not None
            if job.cancel_requested_at is not None:
                run.terminal_reason = "cancelled"
                mark_job_cancelled(session, job)
                return
            rows = list(
                session.scalars(
                    select(EvaluationRunCase).where(
                        EvaluationRunCase.run_id == self.run_id
                    )
                )
            )
            if reason is None and not any(
                row.retrieval_status == "succeeded" for row in rows
            ):
                reason = "evaluation_no_valid_results"
            if reason is not None:
                run.terminal_reason = reason
                mark_job_failed(session, job, RuntimeError(reason))
            else:
                has_errors = any(
                    row.retrieval_status != "succeeded"
                    or row.generation_status in {"unknown", "failed"}
                    for row in rows
                )
                run.terminal_reason = (
                    "completed_with_errors" if has_errors else "completed"
                )
                if has_errors:
                    partial_outcome = {
                        "run_id": self.run_id,
                        "job_id": self.lease.job_id,
                        "index_version_id": snapshot.corpus.index_id,
                        "embedding_version": snapshot.corpus.embedding_version,
                        "answer_version": snapshot.answer_version,
                        "case_count": len(rows),
                        "stage_error_counts": _stage_error_counts(rows),
                        "citation_count": sum(
                            len(
                                GenerationReceipt.model_validate(
                                    row.generation_json or {}
                                ).citation_chunk_ids
                            )
                            for row in rows
                        ),
                    }
                mark_job_succeeded(session, job)
        if partial_outcome is not None:
            logger.warning(
                "evaluation_completed_with_errors", extra=log_extra(**partial_outcome)
            )


def execute_evaluation(
    settings: Settings, lease: ExecutionContext, run_id: str
) -> None:
    try:
        execution = EvaluationExecution(settings, lease, run_id)
    except Exception:  # noqa: BLE001 - finish initialization errors under the current lease
        try:
            with lease.session_factory.begin() as session:
                job = lease.lock_claim(session, allow_cancelled=True)
                if job.cancel_requested_at is not None:
                    set_evaluation_terminal_reason(session, job, "cancelled")
                    mark_job_cancelled(session, job)
                else:
                    reason = "evaluation_execution_failed"
                    set_evaluation_terminal_reason(session, job, reason)
                    mark_job_failed(session, job, RuntimeError(reason))
        except JobLeaseLost:
            pass
        return
    try:
        execution.run()
    except JobLeaseLost:
        return
    except JobCancelled:
        _safe_finish(execution, "cancelled")
    except SnapshotChanged as exc:
        _safe_finish(execution, exc.reason)
    except DocumentImportError:
        _safe_finish(execution, "evaluation_snapshot_changed")
    except Exception:  # noqa: BLE001 - never persist external content in failure reasons
        _safe_finish(execution, "evaluation_execution_failed")


def _safe_finish(execution: EvaluationExecution, reason: str) -> None:
    try:
        execution.finish(reason)
    except JobLeaseLost:
        return
