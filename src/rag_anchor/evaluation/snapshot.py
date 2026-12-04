"""Identify the published corpus and authorization used by an evaluation."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Annotated

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.api.exceptions import (
    DocumentImportError,
    IndexNotReadyError,
    IndexUnavailableError,
)
from rag_anchor.api.response import ValidationIssue
from rag_anchor.db.models import Chunk, ChunkEmbedding, Document, DocumentRevision
from rag_anchor.evaluation.datasets import (
    AccessProof,
    Annotation,
    BoundDatasetCase,
    EvaluationAccess,
    EvaluationDatasets,
    same_source_content,
    scoped_document_annotations,
    text_content_keys,
)
from rag_anchor.evaluation.retrieval_strategy import RetrievalStrategy
from rag_anchor.evaluation.retriever_signature import (
    EVALUATION_RETRIEVER_VERSION,
    SCOPED_EVALUATION_RETRIEVER_VERSION,
)
from rag_anchor.fingerprints import canonical_digest
from rag_anchor.generation.provider import answer_configuration
from rag_anchor.providers.identity import ModelEvidenceCoverage
from rag_anchor.rag.readiness import ensure_queryable

EVALUATION_SCORING_VERSION = "evidence-anchor-v1"
MULTI_EVIDENCE_SCORING_VERSION = "required-evidence-v2"
EQUIVALENT_EVIDENCE_SCORING_VERSION = "equivalent-evidence-v3"
Identifier = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[^\x00]+$")]


class EvaluationInput(BaseModel):
    dataset_id: Identifier
    dataset_version_id: Identifier
    knowledge_base_id: Identifier
    top_k: int = Field(default=5, ge=1, le=5)
    candidate_k: int = Field(default=20, ge=1, le=50)
    retrieval_strategy: RetrievalStrategy = "direct"


class PublishedDocument(BaseModel):
    document_id: str
    revision_id: str
    content_hash: str
    title: str
    source_url: str
    chunk_config_hash: str
    chunk_ids: list[str]
    access: AccessProof

    def annotation(self) -> Annotation:
        return Annotation(self.document_id, self.revision_id, self.content_hash)


class PublishedCorpus(BaseModel):
    knowledge_base_id: str
    name: str
    index_id: str
    scope: str | None
    embedding_model: str
    embedding_version: str
    dimensions: int
    embedding_build_evidence: ModelEvidenceCoverage = Field(
        default_factory=lambda: ModelEvidenceCoverage(status="unverified")
    )
    documents: list[PublishedDocument]


class EvidenceTarget(BaseModel):
    document_id: str
    source_access: AccessProof


class EvaluationSnapshot(BaseModel):
    inputs: EvaluationInput
    dataset_name: str
    dataset_version_number: int
    dataset_digest: str
    source_id: str
    source_scope: str | None
    annotation_access: dict[str, AccessProof]
    target_documents: dict[str, str]
    multi_evidence_targets: dict[str, list[EvidenceTarget]] = Field(
        default_factory=dict
    )
    corpus: PublishedCorpus
    answer_model: str
    answer_version: str
    answer_configuration: str = ""
    worker_config: str
    retrieval_version: str = EVALUATION_RETRIEVER_VERSION
    scoring_version: str = EVALUATION_SCORING_VERSION

    def digest(self) -> str:
        exclude: set[str] = (
            {"multi_evidence_targets"} if not self.multi_evidence_targets else set()
        )
        payload = self.model_dump(mode="json", exclude=exclude)
        if self.inputs.retrieval_strategy == "direct":
            payload["inputs"].pop("retrieval_strategy")
        return canonical_digest(payload)

    def targets_for(self, case_id: str) -> list[EvidenceTarget]:
        if case_id in self.multi_evidence_targets:
            return self.multi_evidence_targets[case_id]
        document_id = self.target_documents.get(case_id)
        if document_id is None:
            return []
        return [
            EvidenceTarget(
                document_id=document_id, source_access=self.annotation_access[case_id]
            )
        ]


@dataclass(frozen=True)
class PreparedEvaluation:
    snapshot: EvaluationSnapshot
    cases: list[BoundDatasetCase]


def published_corpus(
    session: Session, access: EvaluationAccess, kb_id: str
) -> PublishedCorpus:
    kb, scope = access.source(session, kb_id)
    try:
        _, index = ensure_queryable(session, knowledge_base_id=kb_id)
    except IndexNotReadyError:
        raise DocumentImportError("evaluation_index_unpublished", 409) from None
    except IndexUnavailableError:
        raise DocumentImportError("evaluation_index_inconsistent", 409) from None

    settings = access.settings
    if (index.model_key, index.embedding_version) != (
        settings.embedding_model_key,
        settings.embedding_version,
    ):
        raise DocumentImportError("evaluation_embedding_mismatch", 409)
    build_evidence = ModelEvidenceCoverage.model_validate(
        index.embedding_evidence or {"status": "unverified"}
    )
    if build_evidence.status == "conflict":
        raise DocumentImportError("evaluation_embedding_identity_conflict", 409)
    rows = session.execute(
        select(
            Document.id,
            Document.title,
            Document.source_url,
            DocumentRevision.id,
            DocumentRevision.content_hash,
            DocumentRevision.chunk_config_hash,
            Chunk.id,
            ChunkEmbedding.dimensions,
        )
        .join(DocumentRevision, DocumentRevision.id == Document.active_revision_id)
        .join(Chunk, Chunk.revision_id == DocumentRevision.id)
        .join(
            ChunkEmbedding,
            (ChunkEmbedding.chunk_id == Chunk.id)
            & (ChunkEmbedding.index_version_id == index.id),
        )
        .where(
            Document.knowledge_base_id == kb_id,
            DocumentRevision.document_id == Document.id,
            DocumentRevision.status == "active",
        )
        .order_by(Document.id, Chunk.position, Chunk.id)
    )
    documents: dict[str, PublishedDocument] = {}
    for doc_id, title, url, rev, content_hash, config, chunk_id, dim in rows:
        if dim != settings.embedding_dimensions:
            raise DocumentImportError("evaluation_embedding_mismatch", 409)
        if doc_id not in documents:
            proof = access.proof(
                session, kb_id, Annotation(doc_id, rev, content_hash), scope
            )
            if proof is None:
                raise DocumentImportError("source_access_revoked", 403)
            documents[doc_id] = PublishedDocument(
                document_id=doc_id,
                revision_id=rev,
                content_hash=content_hash,
                title=title,
                source_url=url,
                chunk_config_hash=config,
                chunk_ids=[],
                access=proof,
            )
        documents[doc_id].chunk_ids.append(chunk_id)
    return PublishedCorpus(
        knowledge_base_id=kb.id,
        name=kb.name,
        index_id=index.id,
        scope=scope.key if scope is not None else None,
        embedding_model=index.model_key,
        embedding_version=index.embedding_version,
        dimensions=settings.embedding_dimensions,
        embedding_build_evidence=build_evidence,
        documents=list(documents.values()),
    )


def lock_evaluation_sources(
    session: Session, access: EvaluationAccess, source_id: str, target_id: str
) -> None:
    for kb_id in sorted({source_id, target_id}):
        access.source(session, kb_id, lock=True)


def prepare_evaluation(
    session: Session, access: EvaluationAccess, inputs: EvaluationInput
) -> PreparedEvaluation:
    from rag_anchor.db.models import EvaluationDataset
    from rag_anchor.jobs.evaluation import evaluation_config_key

    version = EvaluationDatasets(session, access).get_version(
        inputs.dataset_id, inputs.dataset_version_id
    )
    dataset = session.get(EvaluationDataset, version.dataset_id)
    assert dataset is not None
    cases = [BoundDatasetCase.model_validate(row) for row in version.cases_json]
    same_library = version.source_knowledge_base_id == inputs.knowledge_base_id
    required_ids = {doc_id for case in cases for doc_id in (case.document_ids or ())}
    if required_ids and not same_library:
        raise DocumentImportError("evaluation_document_scope_library_mismatch", 409)
    source_kb, initial_scope = access.source(session, version.source_knowledge_base_id)
    scoped_document_annotations(session, source_kb, required_ids)
    proofs: dict[Annotation, AccessProof] = {}
    for annotation in dict.fromkeys(
        ref for case in cases for ref in case.access_refs()
    ):
        proof = access.proof(
            session, version.source_knowledge_base_id, annotation, initial_scope
        )
        if proof is None:
            raise DocumentImportError("source_access_revoked", 403)
        proofs[annotation] = proof
    for annotation, proof in proofs.items():
        access.probe(annotation, proof)

    lock_evaluation_sources(
        session, access, version.source_knowledge_base_id, inputs.knowledge_base_id
    )
    source_kb, source = access.source(session, version.source_knowledge_base_id)
    if source != initial_scope:
        raise DocumentImportError("source_changed", 409)
    scoped_document_annotations(session, source_kb, required_ids)
    corpus = published_corpus(session, access, inputs.knowledge_base_id)
    expected: dict[str, str] = {}
    issues: list[ValidationIssue] = []

    by_identity: dict[str, list[PublishedDocument]] = defaultdict(list)
    for doc in corpus.documents:
        by_identity[doc.document_id if same_library else doc.title].append(doc)

    for annotation, proof in proofs.items():
        if (
            access.proof(session, version.source_knowledge_base_id, annotation, source)
            != proof
        ):
            raise DocumentImportError("source_changed", 409)

    case_targets: list[
        tuple[BoundDatasetCase, int, Annotation, list[PublishedDocument]]
    ] = []
    revision_ids: set[str] = set()
    for case in cases:
        for number, (requirement, annotation) in enumerate(
            zip(case.requirements(), case.annotation_refs(), strict=True), 1
        ):
            key = (
                annotation.document_id
                if same_library
                else requirement.expected_document
            )
            candidates = by_identity.get(key, [])
            case_targets.append((case, number, annotation, candidates))
            for candidate in candidates:
                if candidate.revision_id != annotation.revision_id:
                    revision_ids.update((candidate.revision_id, annotation.revision_id))

    text_keys = text_content_keys(session, revision_ids)
    legacy_access: dict[str, AccessProof] = {}
    multi_targets: dict[str, list[EvidenceTarget]] = defaultdict(list)
    for case, number, annotation, candidates in case_targets:
        matches = [
            candidate
            for candidate in candidates
            if same_source_content(annotation, candidate.annotation(), text_keys)
        ]
        if len(matches) == 1:
            if case.additional_evidence:
                multi_targets[case.case_id].append(
                    EvidenceTarget(
                        document_id=matches[0].document_id,
                        source_access=proofs[annotation],
                    )
                )
            else:
                expected[case.case_id] = matches[0].document_id
                legacy_access[case.case_id] = proofs[annotation]
        else:
            loc = ["body", "case_id", case.case_id]
            if case.additional_evidence:
                loc.extend(("evidence", str(number)))
            issues.append(
                ValidationIssue(
                    loc=loc,
                    msg=(
                        "目标知识库有多份匹配的已发布文档"
                        if matches
                        else "目标知识库没有匹配的已发布文档"
                    ),
                    type=(
                        "evaluation_target_document_ambiguous"
                        if matches
                        else "evaluation_target_document_missing"
                    ),
                )
            )
    if issues:
        raise DocumentImportError(
            "evaluation_expected_document_unresolved", 409, issues=issues
        )
    scoring_version = EVALUATION_SCORING_VERSION
    if any(case.has_equivalent_evidence() for case in cases):
        scoring_version = EQUIVALENT_EVIDENCE_SCORING_VERSION
    elif multi_targets:
        scoring_version = MULTI_EVIDENCE_SCORING_VERSION
    return PreparedEvaluation(
        EvaluationSnapshot(
            inputs=inputs,
            dataset_name=dataset.name,
            dataset_version_number=version.version_number,
            dataset_digest=version.content_digest,
            source_id=version.source_knowledge_base_id,
            source_scope=source.key if source is not None else None,
            annotation_access=legacy_access,
            target_documents=expected,
            multi_evidence_targets=dict(multi_targets),
            scoring_version=scoring_version,
            retrieval_version=(
                SCOPED_EVALUATION_RETRIEVER_VERSION
                if required_ids
                else EVALUATION_RETRIEVER_VERSION
            ),
            corpus=corpus,
            answer_model=access.settings.answer_model_key,
            answer_version=access.settings.answer_version,
            answer_configuration=answer_configuration(access.settings),
            worker_config=evaluation_config_key(access.settings),
        ),
        cases,
    )
