"""Persist evaluation versions and revalidate their annotation sources."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import PurePath
from time import monotonic
from typing import Any, cast
from uuid import uuid4

from sqlalchemy import String, case, exists, func, select
from sqlalchemy.orm import Session, aliased, defer, sessionmaker

from rag_anchor.api.exceptions import DocumentImportError, ResourceNotFoundError
from rag_anchor.config import Settings
from rag_anchor.db.models import (
    Chunk,
    ChunkEmbedding,
    Document,
    DocumentRetirement,
    DocumentRevision,
    DocumentRevisionInput,
    DocumentSourceContent,
    EvaluationDataset,
    EvaluationDatasetVersion,
    IndexVersion,
    KnowledgeBase,
)
from rag_anchor.db.repositories import approved_cloud_revision, lock_knowledge_base
from rag_anchor.documents.parsers import SUPPORTED_EXTENSIONS
from rag_anchor.evaluation.dataset_import import (
    DatasetCaseInput,
    EvaluationImportError,
    ImportIssue,
    ParsedDataset,
    normalize_evidence,
)
from rag_anchor.fingerprints import canonical_digest
from rag_anchor.sources.cloud_access import (
    ApprovedBinding,
    current_source,
    require_document_access,
    require_retrieval_scope,
)
from rag_anchor.sources.cloud_docs import CLOUD_SOURCE_TYPE
from rag_anchor.uploads.service import PreviewValidationError, decode_text_upload


@dataclass(frozen=True, slots=True)
class Annotation:
    document_id: str
    revision_id: str
    content_hash: str


# Older readers check only annotation. This impossible reference makes them
# redact multi-source cases instead of exposing data protected by newer bindings.
_MULTI_EVIDENCE_LEGACY_MARKER = Annotation("", "", "")
# A reader that drops document_ids must fail its source proof for this case.
_SCOPE_LEGACY_MARKER = Annotation("", "", "document-scope-v1")


class BoundDatasetCase(DatasetCaseInput):
    annotation: Annotation | None = None
    evidence_annotations: tuple[Annotation, ...] = ()
    access_dependencies: tuple[Annotation, ...] = ()

    def annotation_refs(self) -> tuple[Annotation, ...]:
        if self.additional_evidence:
            if len(self.evidence_annotations) != len(self.requirements()):
                raise ValueError("evaluation evidence binding is incomplete")
            return self.evidence_annotations
        return (self.annotation,) if self.annotation is not None else ()

    def access_refs(self) -> tuple[Annotation, ...]:
        refs = dict.fromkeys((*self.annotation_refs(), *self.access_dependencies))
        if self.document_ids is not None:
            refs.pop(_SCOPE_LEGACY_MARKER, None)
        return tuple(refs)


@dataclass(frozen=True, slots=True)
class AccessProof:
    binding_id: str | None = None
    approval_key: str | None = None
    generation: int | None = None


class EvaluationAccess:
    def __init__(
        self, session_factory: sessionmaker[Session], settings: Settings
    ) -> None:
        self.session_factory = session_factory
        self.settings = settings

    def source(
        self, session: Session, kb_id: str, *, lock: bool = False
    ) -> tuple[KnowledgeBase, ApprovedBinding | None]:
        row = (
            lock_knowledge_base(session, kb_id)
            if lock
            else session.get(KnowledgeBase, kb_id, populate_existing=True)
        )
        if row is None:
            raise ResourceNotFoundError("evaluation knowledge base not found")
        if row.status != "active":
            raise DocumentImportError("source_access_revoked", 403)
        return row, require_retrieval_scope(session, self.settings, kb_id)

    def proof(
        self,
        session: Session,
        kb_id: str,
        annotation: Annotation,
        scope: ApprovedBinding | None,
        *,
        require_active_revision: bool = False,
    ) -> AccessProof | None:
        active = aliased(DocumentRevision)
        stmt = (
            select(Document.source_type)
            .join(DocumentRevision, DocumentRevision.document_id == Document.id)
            .join(active, active.id == Document.active_revision_id)
            .where(
                Document.id == annotation.document_id,
                Document.knowledge_base_id == kb_id,
                active.document_id == Document.id,
                active.status == "active",
                DocumentRevision.id == annotation.revision_id,
                DocumentRevision.content_hash == annotation.content_hash,
                DocumentRevision.status.in_(("active", "inactive")),
                ~exists().where(DocumentRetirement.document_id == Document.id),
            )
        )
        if require_active_revision:
            stmt = stmt.where(active.id == annotation.revision_id)
        kind = session.scalar(stmt)
        if kind is None:
            return None
        if kind != CLOUD_SOURCE_TYPE:
            return AccessProof()
        cloud = current_source(session, annotation.document_id)
        if (
            scope is None
            or cloud is None
            or not cloud.allowed
            or not scope.matches(cloud)
            or approved_cloud_revision(session, annotation.revision_id, scope.key)
            is None
        ):
            return None
        return AccessProof(scope.id, scope.key, cloud.generation)

    def probe(
        self,
        annotation: Annotation,
        proof: AccessProof,
        *,
        total_seconds: float = 12,
    ) -> None:
        if proof.binding_id is not None:
            with self.session_factory() as probe_session:
                require_document_access(
                    probe_session,
                    self.settings,
                    annotation.document_id,
                    annotation.revision_id,
                    total_seconds=total_seconds,
                )

    def prepare_readable(
        self,
        kb_id: str,
        refs: Sequence[Annotation],
        *,
        deadline: float | None = None,
        probe_workers: int = 1,
    ) -> dict[Annotation, AccessProof]:
        proofs: dict[Annotation, AccessProof] = {}
        with self.session_factory() as snapshot:
            _, scope = self.source(snapshot, kb_id)
            for ref in set(refs):
                proof = self.proof(snapshot, kb_id, ref, scope)
                if proof is not None:
                    proofs[ref] = proof

        def probe(ref: Annotation, proof: AccessProof) -> bool:
            total_seconds = (
                12.0 if deadline is None else min(12.0, deadline - monotonic())
            )
            if total_seconds <= 0:
                raise DocumentImportError("source_probe_deadline", 503)
            try:
                if deadline is None:
                    self.probe(ref, proof)
                else:
                    self.probe(ref, proof, total_seconds=total_seconds)
            except DocumentImportError as exc:
                if exc.status not in {403, 409}:
                    raise
                return False
            return True

        if deadline is not None and deadline <= monotonic():
            raise DocumentImportError("source_probe_deadline", 503)
        if probe_workers == 1 or deadline is None:
            return {ref: proof for ref, proof in proofs.items() if probe(ref, proof)}
        allowed = {
            ref: proof for ref, proof in proofs.items() if proof.binding_id is None
        }
        remote = {
            ref: proof for ref, proof in proofs.items() if proof.binding_id is not None
        }

        if len(remote) < 2:
            allowed.update(
                (ref, proof) for ref, proof in remote.items() if probe(ref, proof)
            )
            return allowed

        executor = ThreadPoolExecutor(max_workers=probe_workers)
        try:
            futures = {
                executor.submit(probe, ref, proof): ref for ref, proof in remote.items()
            }
            for future in as_completed(futures, timeout=max(0, deadline - monotonic())):
                ref = futures[future]
                if future.result():
                    allowed[ref] = remote[ref]
        except TimeoutError:
            raise DocumentImportError("source_probe_deadline", 503) from None
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        return allowed

    def verify_readable(
        self, session: Session, kb_id: str, allowed: dict[Annotation, AccessProof]
    ) -> set[Annotation]:
        _, current_scope = self.source(session, kb_id, lock=True)
        return {
            ref
            for ref, before in allowed.items()
            if self.proof(session, kb_id, ref, current_scope) == before
        }

    def readable(
        self,
        session: Session,
        kb_id: str,
        refs: Sequence[Annotation],
        *,
        deadline: float | None = None,
        probe_workers: int = 1,
    ) -> set[Annotation]:
        return self.verify_readable(
            session,
            kb_id,
            self.prepare_readable(
                kb_id, refs, deadline=deadline, probe_workers=probe_workers
            ),
        )


def _published_annotations(
    session: Session,
    kb: KnowledgeBase,
    titles: set[str] | None = None,
    document_ids: set[str] | None = None,
) -> dict[str, list[Annotation]]:
    by_title: dict[str, list[Annotation]] = defaultdict(list)
    if (not titles and not document_ids) or kb.active_index_version_id is None:
        return by_title
    published = exists(
        select(ChunkEmbedding.id)
        .join(Chunk, Chunk.id == ChunkEmbedding.chunk_id)
        .where(
            Chunk.revision_id == DocumentRevision.id,
            ChunkEmbedding.index_version_id == kb.active_index_version_id,
        )
    )
    statement = (
        select(
            Document.title,
            Document.id,
            DocumentRevision.id,
            DocumentRevision.content_hash,
        )
        .join(DocumentRevision, DocumentRevision.id == Document.active_revision_id)
        .join(IndexVersion, IndexVersion.id == kb.active_index_version_id)
        .where(
            Document.knowledge_base_id == kb.id,
            DocumentRevision.document_id == Document.id,
            DocumentRevision.status == "active",
            IndexVersion.knowledge_base_id == kb.id,
            IndexVersion.status == "active",
            published,
            ~exists().where(DocumentRetirement.document_id == Document.id),
        )
        .order_by(Document.id)
    )
    if titles is not None:
        statement = statement.where(Document.title.in_(titles))
    if document_ids is not None:
        statement = statement.where(Document.id.in_(document_ids))
    for title, document_id, revision_id, content_hash in session.execute(statement):
        by_title[title].append(
            Annotation(
                document_id=document_id,
                revision_id=revision_id,
                content_hash=content_hash,
            )
        )
    return by_title


def scoped_document_annotations(
    session: Session, kb: KnowledgeBase, document_ids: set[str]
) -> dict[str, Annotation]:
    if not document_ids:
        return {}
    by_title = _published_annotations(session, kb, document_ids=document_ids)
    refs = {ref.document_id: ref for group in by_title.values() for ref in group}
    if refs.keys() != document_ids:
        raise DocumentImportError("evaluation_document_scope_unavailable", 409)
    return refs


TEXT_INPUT_FORMATS = tuple(sorted(ext[1:] for ext in SUPPORTED_EXTENSIONS))
TextContentKeys = dict[str, tuple[str, str]]


def same_source_content(
    left: Annotation, right: Annotation, keys: TextContentKeys
) -> bool:
    left_key = keys.get(left.revision_id)
    right_key = keys.get(right.revision_id)
    if left_key is not None and right_key is not None:
        return left_key == right_key
    return left.content_hash == right.content_hash


def text_content_keys(session: Session, revision_ids: set[str]) -> TextContentKeys:
    """Identify text by its parser format and input digest across revision schemes."""
    if not revision_ids:
        return {}
    original = case(
        (
            DocumentRevisionInput.file_format.in_(TEXT_INPUT_FORMATS),
            func.convert_from(DocumentRevisionInput.content_bytes, "UTF8"),
        ),
        else_=DocumentSourceContent.content,
    )
    filename = Chunk.metadata_json["filename"].as_string()
    suffix = func.lower(func.coalesce(filename, Document.external_id), type_=String())
    markdown = case(
        (
            DocumentRevisionInput.file_format.is_not(None),
            DocumentRevisionInput.file_format.in_(("md", "markdown")),
        ),
        else_=suffix.regexp_match(r"\.(md|markdown)$"),
    )
    line_feeds = func.replace(original, "\r\n", "\n", type_=String())
    # Markdown treats lone CR as a newline as well. Hash in PostgreSQL to
    # avoid transferring original documents during an evaluation comparison.
    normalized = case(
        (markdown, func.replace(line_feeds, "\r", "\n", type_=String())),
        else_=line_feeds,
    )
    normalized_digest = func.encode(
        func.sha256(func.convert_to(normalized, "UTF8")),
        "hex",
        type_=String(),
    )
    rows = session.execute(
        select(
            DocumentRevision.id,
            DocumentRevision.content_hash,
            Document.external_id,
            DocumentRevisionInput.file_format,
            normalized_digest,
            filename,
        )
        .select_from(Chunk)
        .join(DocumentRevision, DocumentRevision.id == Chunk.revision_id)
        .join(Document, Document.id == DocumentRevision.document_id)
        .outerjoin(
            DocumentRevisionInput,
            DocumentRevisionInput.revision_id == DocumentRevision.id,
        )
        .outerjoin(
            DocumentSourceContent,
            (DocumentSourceContent.document_id == Document.id)
            & (DocumentSourceContent.content_hash == DocumentRevision.content_hash)
            & DocumentRevisionInput.revision_id.is_(None),
        )
        .where(Chunk.position == 0, DocumentRevision.id.in_(revision_ids))
    )
    keys: TextContentKeys = {}
    for (
        revision_id,
        content_hash,
        external_id,
        file_format,
        digest,
        name,
    ) in rows:
        if file_format:
            extension = "." + file_format
        else:
            extension = PurePath(name or external_id).suffix.lower()
        if extension in SUPPORTED_EXTENSIONS:
            keys[revision_id] = (
                "txt" if extension == ".txt" else "markdown",
                digest or content_hash,
            )
    return keys


def _source_texts(session: Session, annotation: Annotation) -> list[str]:
    source = session.scalar(
        select(DocumentSourceContent.content).where(
            DocumentSourceContent.document_id == annotation.document_id,
            DocumentSourceContent.content_hash == annotation.content_hash,
        )
    )
    if source is not None:
        return [normalize_evidence(source)]
    saved_text = session.scalar(
        select(DocumentRevisionInput.content_bytes).where(
            DocumentRevisionInput.revision_id == annotation.revision_id,
            DocumentRevisionInput.file_format.in_(TEXT_INPUT_FORMATS),
        )
    )
    originals: list[str] = []
    if saved_text is not None:
        try:
            originals.append(normalize_evidence(decode_text_upload(saved_text)))
        except PreviewValidationError:
            return []
    parsed = session.scalar(
        select(DocumentRevisionInput.normalized_json).where(
            DocumentRevisionInput.revision_id == annotation.revision_id
        )
    )
    if isinstance(parsed, dict):
        raw_sections: object = parsed.get("sections")
        if isinstance(raw_sections, list):
            texts = [
                section["text"]
                for section in cast(list[dict[str, Any]], raw_sections)
                if isinstance(section.get("text"), str)
            ]
            if texts:
                return [*originals, normalize_evidence("\n".join(texts))]
    return originals or [
        normalize_evidence(chunk_text)
        for chunk_text in session.scalars(
            select(Chunk.text).where(Chunk.revision_id == annotation.revision_id)
        )
    ]


class EvaluationDatasets:
    def __init__(self, session: Session, access: EvaluationAccess) -> None:
        self.session = session
        self.access = access

    def draft_annotations(
        self, kb_id: str, titles: set[str], document_ids: tuple[str, ...] | None = None
    ) -> set[Annotation]:
        if not titles:
            return set()
        with self.access.session_factory() as snapshot:
            kb, _ = self.access.source(snapshot, kb_id)
            matches = _published_annotations(
                snapshot, kb, titles, set(document_ids) if document_ids else None
            )
            if any(len(matches[title]) != 1 for title in titles):
                raise ResourceNotFoundError("draft evidence unavailable")
            return {matches[title][0] for title in titles}

    def bind(self, kb_id: str, parsed: ParsedDataset) -> tuple[BoundDatasetCase, ...]:
        cases: list[BoundDatasetCase] = []
        issues = list(parsed.issues)
        proofs: dict[Annotation, AccessProof] = {}
        texts: dict[Annotation, list[str]] = {}
        with self.access.session_factory() as snapshot:
            kb, scope = self.access.source(snapshot, kb_id)
            index_id = kb.active_index_version_id
            titles = {
                requirement.expected_document
                for case in parsed.cases
                for requirement in case.requirements()
            }
            by_title = _published_annotations(snapshot, kb, titles)
            selected_ids = {
                doc_id for case in parsed.cases for doc_id in (case.document_ids or ())
            }
            selected = scoped_document_annotations(snapshot, kb, selected_ids)
            for ref in selected.values():
                proof = self.access.proof(
                    snapshot, kb_id, ref, scope, require_active_revision=True
                )
                if proof is None:
                    raise DocumentImportError("source_access_revoked", 403)
                proofs[ref] = proof
            for case in parsed.cases:
                refs: list[Annotation] = []
                requirements = case.requirements()
                for requirement in requirements:
                    number = requirement.source_column
                    suffix = f"_{number}" if number > 1 else ""
                    document_field = "expected_document" + suffix
                    anchor_field = "evidence_anchor" + suffix
                    matches = by_title.get(requirement.expected_document, [])
                    if case.document_ids:
                        matches = [
                            ref
                            for ref in matches
                            if ref.document_id in case.document_ids
                        ]
                    if len(matches) != 1:
                        issues.append(
                            ImportIssue(
                                case.source_row,
                                document_field,
                                "请填写标注知识库内唯一的已发布文档名称",
                            )
                        )
                        continue
                    ref = matches[0]
                    if ref not in proofs:
                        proof = self.access.proof(
                            snapshot, kb_id, ref, scope, require_active_revision=True
                        )
                        if proof is None:
                            issues.append(
                                ImportIssue(
                                    case.source_row,
                                    document_field,
                                    "标注文档不可用",
                                )
                            )
                            continue
                        proofs[ref] = proof
                    if ref not in texts:
                        texts[ref] = _source_texts(snapshot, ref)
                    anchor = normalize_evidence(requirement.evidence_anchor)
                    if not any(anchor in text for text in texts[ref]):
                        issues.append(
                            ImportIssue(
                                case.source_row,
                                anchor_field,
                                "原文依据无法在已发布文档版本中定位",
                            )
                        )
                        continue
                    if any(
                        not any(alternate in text for text in texts[ref])
                        for alternate in map(
                            normalize_evidence, requirement.equivalent_anchors
                        )
                    ):
                        issues.append(
                            ImportIssue(
                                case.source_row,
                                "equivalent_anchors" + suffix,
                                "有等价原文无法在本组已发布文档版本中定位",
                            )
                        )
                        continue
                    refs.append(ref)
                if len(refs) == len(requirements):
                    cases.append(
                        BoundDatasetCase(
                            **case.model_dump(),
                            annotation=(
                                _MULTI_EVIDENCE_LEGACY_MARKER
                                if len(refs) > 1
                                else next(iter(refs), None)
                            ),
                            evidence_annotations=tuple(refs) if len(refs) > 1 else (),
                            access_dependencies=tuple(
                                selected[doc_id] for doc_id in (case.document_ids or ())
                            ),
                        )
                    )

        for ref, proof in proofs.items():
            self.access.probe(ref, proof)

        kb, scope = self.access.source(self.session, kb_id, lock=True)
        if (titles or selected_ids) and (
            kb.active_index_version_id != index_id
            or _published_annotations(self.session, kb, titles) != by_title
            or scoped_document_annotations(self.session, kb, selected_ids) != selected
        ):
            raise DocumentImportError("source_changed", 409)
        if any(
            self.access.proof(
                self.session, kb_id, ref, scope, require_active_revision=True
            )
            != proof
            for ref, proof in proofs.items()
        ):
            raise DocumentImportError("source_changed", 409)
        if issues:
            raise EvaluationImportError(issues, valid_count=len(cases))
        return tuple(cases)

    def create(
        self, name: str, admin_id: str, kb_id: str, cases: Sequence[BoundDatasetCase]
    ) -> tuple[EvaluationDataset, EvaluationDatasetVersion]:
        dataset = EvaluationDataset(
            id=uuid4().hex, name=name, created_by_admin_id=admin_id
        )
        self.session.add(dataset)
        self.session.flush()
        return dataset, self._save_version(dataset.id, 1, kb_id, cases)

    def add_version(
        self, dataset_id: str, kb_id: str, cases: Sequence[BoundDatasetCase]
    ) -> EvaluationDatasetVersion:
        if (
            self.session.get(EvaluationDataset, dataset_id, with_for_update=True)
            is None
        ):
            raise ResourceNotFoundError("evaluation dataset not found")
        self.versions(dataset_id)
        latest = self.session.scalar(
            select(func.max(EvaluationDatasetVersion.version_number)).where(
                EvaluationDatasetVersion.dataset_id == dataset_id
            )
        )
        return self._save_version(dataset_id, (latest or 0) + 1, kb_id, cases)

    def _save_version(
        self,
        dataset_id: str,
        number: int,
        kb_id: str,
        cases: Sequence[BoundDatasetCase],
    ) -> EvaluationDatasetVersion:
        content: list[dict[str, Any]] = []
        for item in cases:
            if (
                item.document_ids is not None
                and _SCOPE_LEGACY_MARKER not in item.access_dependencies
            ):
                item = item.model_copy(
                    update={
                        "access_dependencies": (
                            *item.access_dependencies,
                            _SCOPE_LEGACY_MARKER,
                        ),
                    }
                )
            case_data = item.model_dump(mode="json")
            if case_data["document_ids"] is None:
                del case_data["document_ids"]
            if not case_data["access_dependencies"]:
                del case_data["access_dependencies"]
            # Preserve the historical digest for datasets without aliases.
            for group in (case_data, *case_data["additional_evidence"]):
                if not group["equivalent_anchors"]:
                    del group["equivalent_anchors"]
            content.append(case_data)
        version = EvaluationDatasetVersion(
            id=uuid4().hex,
            dataset_id=dataset_id,
            version_number=number,
            source_knowledge_base_id=kb_id,
            cases_json=content,
            content_digest=canonical_digest([kb_id, content]),
        )
        self.session.add(version)
        self.session.flush()
        return version

    def all_datasets(
        self, dataset_id: str | None = None
    ) -> list[tuple[EvaluationDataset, EvaluationDatasetVersion]]:
        statement = (
            select(EvaluationDataset, EvaluationDatasetVersion)
            .options(defer(EvaluationDatasetVersion.cases_json))
            .join(
                EvaluationDatasetVersion,
                EvaluationDatasetVersion.dataset_id == EvaluationDataset.id,
            )
            .order_by(
                EvaluationDataset.created_at.desc(),
                EvaluationDataset.id,
                EvaluationDatasetVersion.version_number.desc(),
            )
        )
        if dataset_id is not None:
            statement = statement.where(EvaluationDataset.id == dataset_id)
        pairs = self.session.execute(statement).all()
        visible: dict[str, tuple[EvaluationDataset, EvaluationDatasetVersion]] = {}
        for dataset, version in pairs:
            if dataset.id not in visible and self._is_scoped(version):
                visible[dataset.id] = (dataset, version)
        if dataset_id is not None and pairs and not visible:
            raise DocumentImportError("source_access_revoked", 403)
        return list(visible.values())

    def versions(self, dataset_id: str) -> list[EvaluationDatasetVersion]:
        if self.session.get(EvaluationDataset, dataset_id) is None:
            raise ResourceNotFoundError("evaluation dataset not found")
        versions = self.session.scalars(
            select(EvaluationDatasetVersion)
            .options(defer(EvaluationDatasetVersion.cases_json))
            .where(EvaluationDatasetVersion.dataset_id == dataset_id)
            .order_by(EvaluationDatasetVersion.version_number.desc())
        ).all()
        readable = [item for item in versions if self._is_scoped(item)]
        if not readable and versions:
            raise DocumentImportError("source_access_revoked", 403)
        return readable

    def _is_scoped(self, version: EvaluationDatasetVersion) -> bool:
        try:
            self.access.source(self.session, version.source_knowledge_base_id)
        except DocumentImportError as exc:
            if exc.status != 403:
                raise
            return False
        return True

    def get_version(self, dataset_id: str, version_id: str) -> EvaluationDatasetVersion:
        row = self.session.get(EvaluationDatasetVersion, version_id)
        if row is None or row.dataset_id != dataset_id:
            raise ResourceNotFoundError("evaluation dataset version not found")
        return row
