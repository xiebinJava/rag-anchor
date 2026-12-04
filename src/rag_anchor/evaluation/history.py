"""Protected run history, filtering, and exact evidence reads."""

from __future__ import annotations

from typing import cast

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.admin.service import find_citation_chunk
from rag_anchor.api.exceptions import DocumentImportError, ResourceNotFoundError
from rag_anchor.db.models import EvaluationRun, Job
from rag_anchor.evaluation.datasets import EvaluationAccess
from rag_anchor.evaluation.runs import (
    AvailableEvaluationCase,
    EvaluationRunData,
    visible_run,
    visible_runs,
)


class EvaluationEvidence(BaseModel):
    case_id: str
    chunk_id: str
    document_id: str
    revision_id: str
    title: str
    position: int
    rank: int
    cited: bool
    content: str
    source_location: dict[str, object] | None = None


def read_evaluation_evidence(
    session: Session, access: EvaluationAccess, run_id: str, case_id: str, chunk_id: str
) -> EvaluationEvidence:
    view = visible_run(session, access, run_id)
    if (case_id, chunk_id) in view.changed_evidence:
        raise DocumentImportError("source_changed", 409)
    case = next((case for case in view.cases if case.case_id == case_id), None)
    if not isinstance(case, AvailableEvaluationCase):
        raise ResourceNotFoundError("evaluation evidence not found")
    hit = next((hit for hit in case.hits if hit.chunk_id == chunk_id), None)
    if hit is None:
        raise ResourceNotFoundError("evaluation evidence not found")
    snapshot = view.state.snapshot
    record = find_citation_chunk(
        session, snapshot.corpus.knowledge_base_id, hit.document_id, hit.chunk_id
    )
    if record is None or record[0].revision_id != hit.revision_id:
        raise ResourceNotFoundError("evaluation evidence not found")
    published = next(
        doc
        for doc in snapshot.corpus.documents
        if doc.document_id == hit.document_id and doc.revision_id == hit.revision_id
    )
    chunk, _ = record
    location: object = (chunk.metadata_json or {}).get("source_location")
    return EvaluationEvidence(
        case_id=case_id,
        chunk_id=chunk_id,
        document_id=hit.document_id,
        revision_id=hit.revision_id,
        title=published.title,
        position=chunk.position,
        rank=hit.rank,
        cited=hit.chunk_id in case.citation_chunk_ids,
        content=chunk.text,
        source_location=cast(dict[str, object], location)
        if isinstance(location, dict)
        else None,
    )


def list_evaluation_runs(
    session: Session,
    access: EvaluationAccess,
    *,
    offset: int,
    limit: int,
    dataset_id: str | None,
    knowledge_base_id: str | None,
    status: str | None,
) -> tuple[list[EvaluationRunData], int]:
    statement = (
        select(
            EvaluationRun.id,
            EvaluationRun.snapshot_json["source_id"].astext,
            Job.knowledge_base_id,
        )
        .join(Job, Job.id == EvaluationRun.job_id)
        .order_by(EvaluationRun.created_at.desc(), EvaluationRun.id.desc())
    )
    if dataset_id is not None:
        statement = statement.where(
            EvaluationRun.snapshot_json["inputs"]["dataset_id"].astext == dataset_id
        )
    if knowledge_base_id is not None:
        statement = statement.where(Job.knowledge_base_id == knowledge_base_id)
    if status is not None:
        statement = statement.where(Job.status == status)
    scope: dict[str, bool] = {}
    visible_ids: list[str] = []
    for run_id, source_id, target_id in session.execute(statement):
        libraries = {source_id, target_id}
        for kb_id in libraries - scope.keys():
            try:
                access.source(session, kb_id)
            except DocumentImportError as exc:
                if exc.status != 403:
                    raise
                scope[kb_id] = False
            else:
                scope[kb_id] = True
        if all(scope[kb_id] for kb_id in libraries):
            visible_ids.append(run_id)
    page = visible_ids[offset : offset + limit]
    views = visible_runs(session, access, page)
    return [views[run_id].summary() for run_id in page], len(visible_ids)
