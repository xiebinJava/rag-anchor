"""Opt-in question retention and same-library turn orchestration."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Annotated, Literal, cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.api.exceptions import (
    DatabaseUnavailableError,
    DocumentImportError,
    IndexNotReadyError,
    IndexUnavailableError,
    ResourceNotFoundError,
)
from rag_anchor.api.query import ConsoleQueryData, query_data
from rag_anchor.config import Settings
from rag_anchor.db.models import AskConversation, AskTurn
from rag_anchor.embeddings.provider import EmbeddingProviderError
from rag_anchor.evaluation.datasets import (
    Annotation,
    EvaluationAccess,
    scoped_document_annotations,
)
from rag_anchor.feedback import evidence_annotations
from rag_anchor.feedback_receipts import (
    MAX_ANSWER,
    EvidenceIdentity,
    FeedbackReceipts,
    answer_digest,
)
from rag_anchor.fingerprints import canonical_digest
from rag_anchor.generation.provider import AnswerProviderError
from rag_anchor.rag.document_scope import DocumentScope
from rag_anchor.rag.followup import resolve_followup
from rag_anchor.rag.models import QueryResult
from rag_anchor.rag.query import QueryService
from rag_anchor.rag.readiness import ensure_queryable

RETENTION = timedelta(days=30)
EXECUTION_SECONDS = 110
LEASE = timedelta(seconds=EXECUTION_SECONDS + 15)
MAX_TURNS = 50
MAX_CONTEXT_REFS = 10
TurnStatus = Literal[
    "running", "answered", "no_answer", "needs_clarification", "failed", "restricted"
]
Authorizer = Callable[[str, str], None]


class ConversationData(BaseModel):
    id: str
    knowledge_base_id: str
    title: str
    document_ids: DocumentScope | None = None
    version: int
    created_at: datetime
    updated_at: datetime
    expires_at: datetime


class TurnData(BaseModel):
    id: str
    client_turn_id: str
    sequence: int
    status: TurnStatus
    trace_id: str | None = None
    question: str | None = None
    standalone_question: str | None = None
    answer: ConsoleQueryData | None = None
    failure: str | None = None


class ConversationInput(BaseModel):
    client_conversation_id: str = Field(min_length=1, max_length=128)
    knowledge_base_id: str = Field(min_length=1, max_length=128)
    title: str | None = Field(default=None, min_length=1, max_length=128)


class NewConversation(ConversationInput):
    @model_validator(mode="before")
    @classmethod
    def reject_document_scope(cls, value: object) -> object:
        if isinstance(value, dict) and "document_ids" in value:
            raise ValueError("use the scoped conversation endpoint for document_ids")
        return cast(object, value)


class NewScopedConversation(ConversationInput):
    model_config = ConfigDict(extra="forbid")

    document_ids: DocumentScope


class NewTurn(BaseModel):
    client_turn_id: str = Field(min_length=1, max_length=128)
    expected_previous_turn_id: str | None = Field(max_length=128)
    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ]
    use_context: bool = True


@dataclass(frozen=True, slots=True)
class ClaimedTurn:
    id: str
    conversation_id: str
    knowledge_base_id: str
    question: str
    use_context: bool
    document_ids: tuple[str, ...]
    execution_until: datetime


def _refs(turn: AskTurn) -> tuple[EvidenceIdentity, ...]:
    return tuple(
        EvidenceIdentity.model_validate(item)
        for item in (*turn.evidence, *turn.context_evidence)
    )


def _status(turn: AskTurn) -> TurnStatus:
    if turn.status == "running" and turn.execution_until <= datetime.now(UTC):
        return "failed"
    return cast(TurnStatus, turn.status)


class Conversations:
    def __init__(
        self,
        settings: Settings,
        factory: sessionmaker[Session],
        query: QueryService,
        authorize: Authorizer,
        receipts: FeedbackReceipts | None,
    ) -> None:
        self.settings = settings
        self.factory = factory
        self.query = query
        self.authorize = authorize
        self.receipts = receipts
        self.access = EvaluationAccess(factory, settings)

    def available(self, kb_id: str, gateway: str) -> None:
        self.authorize(kb_id, gateway)

    def create(
        self,
        session: Session,
        owner: str,
        body: NewConversation | NewScopedConversation,
        gateway: str,
    ) -> tuple[ConversationData, bool]:
        self._enabled()
        self.available(body.knowledge_base_id, gateway)
        scope = body.document_ids if isinstance(body, NewScopedConversation) else ()
        if scope:
            self._read_access(
                session, body.knowledge_base_id, scope, (), deadline=monotonic() + 15
            )
        else:
            self.access.source(session, body.knowledge_base_id, lock=True)
        now = datetime.now(UTC)
        digest = canonical_digest(body.model_dump())
        new_id = session.scalar(
            insert(AskConversation)
            .values(
                id=uuid4().hex,
                admin_id=owner,
                client_conversation_id=body.client_conversation_id,
                knowledge_base_id=body.knowledge_base_id,
                scope_kind="documents" if scope else "whole",
                document_ids=list(scope) if scope else None,
                request_digest=digest,
                title=body.title or f"问答 · {now:%Y-%m-%d}",
                version=1,
                created_at=now,
                updated_at=now,
                expires_at=now + RETENTION,
            )
            .on_conflict_do_nothing(constraint="uq_ask_conversation_client")
            .returning(AskConversation.id)
        )
        row = session.scalar(
            select(AskConversation).where(
                AskConversation.admin_id == owner,
                AskConversation.client_conversation_id == body.client_conversation_id,
            )
        )
        assert row is not None
        if row.request_digest != digest:
            raise DocumentImportError("conversation_request_changed", 409)
        self._ensure_alive(row)
        return ConversationData.model_validate(
            row, from_attributes=True
        ), new_id is not None

    def get(
        self, session: Session, owner: str, conversation_id: str
    ) -> AskConversation:
        row = session.scalar(
            select(AskConversation)
            .where(
                AskConversation.id == conversation_id,
                AskConversation.admin_id == owner,
            )
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise ResourceNotFoundError("conversation not found")
        self._ensure_alive(row)
        return row

    def rename(
        self,
        session: Session,
        owner: str,
        conversation_id: str,
        version: int,
        title: str,
        gateway: str,
    ) -> ConversationData:
        row = self.get(session, owner, conversation_id)
        self.available(row.knowledge_base_id, gateway)
        self.access.source(session, row.knowledge_base_id, lock=True)
        row = self._lock(session, row.id)
        if row.version != version:
            raise DocumentImportError("conversation_changed", 409)
        row.title = title
        row.version += 1
        row.updated_at = datetime.now(UTC)
        return ConversationData.model_validate(row, from_attributes=True)

    def remove(self, session: Session, owner: str, conversation_id: str) -> None:
        row = session.get(
            AskConversation,
            conversation_id,
            with_for_update=True,
            populate_existing=True,
        )
        if row is None or row.admin_id != owner:
            raise ResourceNotFoundError("conversation not found")
        if row.deleted_at is None:
            row.deleted_at = datetime.now(UTC)
            row.version += 1

    def claim(
        self,
        session: Session,
        owner: str,
        conversation_id: str,
        body: NewTurn,
        gateway: str,
    ) -> tuple[ClaimedTurn | None, str]:
        self._enabled()
        row = self.get(session, owner, conversation_id)
        self.available(row.knowledge_base_id, gateway)
        self.access.source(session, row.knowledge_base_id, lock=True)
        row = self._lock(session, row.id)
        latest = session.scalar(
            select(AskTurn)
            .where(
                AskTurn.conversation_id == row.id,
            )
            .order_by(AskTurn.sequence.desc())
            .limit(1)
            .with_for_update()
        )
        now = datetime.now(UTC)
        if (
            latest is not None
            and latest.status == "running"
            and latest.execution_until <= now
        ):
            latest.status = "failed"
            latest.failure = "execution_timeout"
        digest = canonical_digest(body.model_dump())
        existing = session.scalar(
            select(AskTurn).where(
                AskTurn.conversation_id == row.id,
                AskTurn.client_turn_id == body.client_turn_id,
            )
        )
        if existing is not None:
            if digest != existing.request_digest:
                raise DocumentImportError("turn_request_changed", 409)
            return None, existing.id
        if latest is not None and latest.status == "running":
            raise DocumentImportError("turn_in_progress", 409)
        if body.expected_previous_turn_id != (latest.id if latest else None):
            raise DocumentImportError("previous_turn_changed", 409)
        sequence = latest.sequence + 1 if latest else 1
        if sequence > MAX_TURNS:
            raise DocumentImportError("conversation_turn_limit", 409)
        scope = tuple(row.document_ids or ())
        if scope:
            self._scope_refs(session, row.knowledge_base_id, scope)
        turn = AskTurn(
            id=uuid4().hex,
            conversation_id=row.id,
            scope_kind=row.scope_kind,
            client_turn_id=body.client_turn_id,
            sequence=sequence,
            request_digest=digest,
            question=body.question,
            status="running",
            trace_id=uuid4().hex,
            evidence=[],
            context_evidence=[],
            context_turn_ids=[],
            execution_until=now + timedelta(seconds=EXECUTION_SECONDS),
            lease_until=now + LEASE,
        )
        session.add(turn)
        session.flush()
        return ClaimedTurn(
            turn.id,
            row.id,
            row.knowledge_base_id,
            body.question,
            body.use_context,
            scope,
            turn.execution_until,
        ), turn.id

    def present(
        self,
        session: Session,
        conversation: AskConversation,
        turns: Sequence[AskTurn],
        *,
        deadline: float | None = None,
        probe_workers: int = 1,
    ) -> list[TurnData]:
        by_id = {turn.id: _refs(turn) for turn in turns}
        proofs: dict[str, tuple[Annotation, ...]] = {}
        for turn_id, refs in by_id.items():
            try:
                proofs[turn_id] = evidence_annotations(session, refs)
            except ResourceNotFoundError:
                continue
        try:
            readable = self._read_access(
                session,
                conversation.knowledge_base_id,
                tuple(conversation.document_ids or ()),
                tuple({ref for refs in proofs.values() for ref in refs}),
                deadline=deadline,
                probe_workers=probe_workers,
            )
        except DocumentImportError as exc:
            if exc.reason != "document_scope_unavailable":
                raise
            self._lock(session, conversation.id)
            return [
                TurnData(
                    id=turn.id,
                    client_turn_id=turn.client_turn_id,
                    sequence=turn.sequence,
                    status="restricted",
                    failure=exc.reason,
                )
                for turn in turns
            ]
        self._lock(session, conversation.id)
        result: list[TurnData] = []
        for turn in turns:
            status = _status(turn)
            visible = turn.id in proofs and set(proofs[turn.id]) <= readable
            data = TurnData(
                id=turn.id,
                client_turn_id=turn.client_turn_id,
                sequence=turn.sequence,
                status=status if visible else "restricted",
            )
            if visible:
                data.trace_id = turn.trace_id
                data.question = turn.question
                data.standalone_question = turn.standalone_question
                data.failure = turn.failure or (
                    "execution_timeout"
                    if turn.status == "running" and status == "failed"
                    else None
                )
                if turn.result_json:
                    data.answer = ConsoleQueryData.model_validate(
                        turn.result_json["data"]
                    )
                    self._receipt(conversation, turn, data.answer, by_id[turn.id])
            result.append(data)
        return result

    def execute(self, claim: ClaimedTurn, gateway: str, *, deadline: float) -> None:
        refs: tuple[EvidenceIdentity, ...] = ()
        context_ids: list[str] = []
        question: str | None = None
        result: QueryResult | None = None
        status: TurnStatus = "failed"
        failure: str | None = None
        try:
            self.available(claim.knowledge_base_id, gateway)
            if claim.document_ids:
                self._verify_context(claim, (), deadline=deadline)
            context, refs, context_ids = self._context(
                claim, gateway, deadline=deadline
            )
            budget = (
                self.settings.embedding_total_timeout_seconds
                + self.settings.answer_total_timeout_seconds
            )
            if deadline - monotonic() <= budget:
                raise DocumentImportError("execution_timeout", 503)
            if len(refs) > MAX_CONTEXT_REFS:
                question, refs, context_ids = None, (), []
            else:
                question = resolve_followup(
                    self.settings,
                    claim.question,
                    context,
                    deadline - monotonic() - budget,
                )
            if question is None:
                status = "needs_clarification"
            else:
                if deadline - monotonic() <= budget:
                    raise DocumentImportError("execution_timeout", 503)
                self.available(claim.knowledge_base_id, gateway)
                self._verify_context(claim, refs, deadline=deadline)
                if deadline - monotonic() <= budget:
                    raise DocumentImportError("execution_timeout", 503)
                result = self.query.query(
                    question,
                    5,
                    knowledge_base_id=claim.knowledge_base_id,
                    subquery_pilot=True,
                    document_ids=claim.document_ids,
                    deadline=deadline,
                )
                if claim.document_ids and any(
                    hit.chunk.document_id not in claim.document_ids
                    for hit in result.evidence
                ):
                    raise DocumentImportError("document_scope_unavailable", 409)
                status = "no_answer" if result.no_answer else "answered"
            self._finish(
                claim,
                status,
                failure,
                question,
                result,
                refs,
                context_ids,
                deadline=deadline,
            )
            return
        except DocumentImportError as exc:
            failure = (
                exc.reason
                if exc.reason == "document_scope_unavailable"
                else "source_unavailable"
                if exc.status == 403
                else "request_retry"
            )
        except (
            DatabaseUnavailableError,
            IndexUnavailableError,
            IndexNotReadyError,
            EmbeddingProviderError,
            AnswerProviderError,
        ):
            failure = "request_retry"
        self._finish(claim, "failed", failure, None, None, (), [], deadline=deadline)

    def _context(
        self,
        claim: ClaimedTurn,
        gateway: str,
        *,
        deadline: float,
    ) -> tuple[list[dict[str, str]], tuple[EvidenceIdentity, ...], list[str]]:
        if not claim.use_context:
            return [], (), []
        with self.factory() as session:
            conversation = session.get_one(AskConversation, claim.conversation_id)
            self.available(conversation.knowledge_base_id, gateway)
            rows = session.scalars(
                select(AskTurn)
                .where(
                    AskTurn.conversation_id == conversation.id,
                    AskTurn.status.in_(("answered", "no_answer")),
                    AskTurn.id != claim.id,
                )
                .order_by(AskTurn.sequence.desc())
                .limit(2)
            ).all()
            presented = self.present(
                session,
                conversation,
                rows,
                deadline=deadline,
            )
            context: list[dict[str, str]] = []
            all_refs: dict[str, EvidenceIdentity] = {}
            ids: list[str] = []
            for source, permitted in zip(rows, presented, strict=True):
                if permitted.status == "restricted":
                    break
                context.append(
                    {
                        "original": source.question,
                        "standalone": source.standalone_question or source.question,
                        "answer": permitted.answer.answer or ""
                        if permitted.answer
                        else "",
                    }
                )
                all_refs.update({ref.chunk_id: ref for ref in _refs(source)})
                ids.append(source.id)
            return context, tuple(all_refs.values()), ids

    def _scope_refs(
        self, session: Session, kb_id: str, document_ids: tuple[str, ...]
    ) -> tuple[Annotation, ...]:
        if not document_ids:
            return ()
        kb, _ = self.access.source(session, kb_id)
        try:
            return tuple(
                scoped_document_annotations(session, kb, set(document_ids)).values()
            )
        except DocumentImportError as exc:
            if exc.reason != "evaluation_document_scope_unavailable":
                raise
            raise DocumentImportError("document_scope_unavailable", 409) from None

    def _read_access(
        self,
        session: Session,
        kb_id: str,
        document_ids: tuple[str, ...],
        evidence: tuple[Annotation, ...],
        *,
        deadline: float | None,
        probe_workers: int = 1,
    ) -> set[Annotation]:
        scope = self._scope_refs(session, kb_id, document_ids)
        readable = self.access.readable(
            session,
            kb_id,
            tuple(set(scope).union(evidence)),
            deadline=deadline,
            probe_workers=probe_workers,
        )
        if scope and (
            not set(scope) <= readable
            or self._scope_refs(session, kb_id, document_ids) != scope
        ):
            raise DocumentImportError("document_scope_unavailable", 409)
        return readable.intersection(evidence)

    def _verify_context(
        self, claim: ClaimedTurn, ids: tuple[EvidenceIdentity, ...], *, deadline: float
    ) -> None:
        with self.factory() as session:
            refs = evidence_annotations(session, ids)
            if self._read_access(
                session,
                claim.knowledge_base_id,
                claim.document_ids,
                refs,
                deadline=deadline,
            ) != set(refs):
                raise DocumentImportError("source_access_revoked", 403)
            self._lock(session, claim.conversation_id)

    def _finish(
        self,
        claim: ClaimedTurn,
        status: TurnStatus,
        failure: str | None,
        question: str | None,
        result: QueryResult | None,
        dependencies: tuple[EvidenceIdentity, ...],
        context_ids: list[str],
        *,
        deadline: float,
    ) -> None:
        if monotonic() >= deadline:
            status, failure, question, result = (
                "failed",
                "execution_timeout",
                None,
                None,
            )
            dependencies, context_ids = (), []
        evidence = tuple(
            EvidenceIdentity(
                document_id=item.chunk.document_id,
                revision_id=item.chunk.revision_id,
                chunk_id=item.chunk.chunk_id,
            )
            for item in (result.evidence if result else ())
        )
        with self.factory.begin() as session:
            refs = evidence_annotations(session, (*evidence, *dependencies))
            if self._read_access(
                session,
                claim.knowledge_base_id,
                claim.document_ids if status != "failed" else (),
                refs,
                deadline=deadline,
            ) != set(refs):
                raise DocumentImportError("source_access_revoked", 403)
            conversation = self._lock(session, claim.conversation_id)
            turn = session.get_one(
                AskTurn, claim.id, with_for_update=True, populate_existing=True
            )
            now = datetime.now(UTC)
            if turn.status != "running" or turn.lease_until <= now:
                return
            if monotonic() >= deadline or turn.execution_until <= now:
                status, failure, result = "failed", "execution_timeout", None
                question, evidence, dependencies, context_ids = None, (), (), []
            if result is not None:
                _, index = ensure_queryable(
                    session,
                    knowledge_base_id=claim.knowledge_base_id,
                    document_ids=claim.document_ids,
                )
                if result.index_version_id != index.id:
                    raise IndexUnavailableError(
                        "conversation index changed before commit"
                    )
                turn.index_id = index.id
                turn.result_json = {
                    "data": query_data(result).model_dump(mode="json"),
                    "retrieval_version": result.retriever_version,
                    "embedding_model": result.embedding_model_key,
                    "answer_model": result.generator_model_key,
                }
            turn.status = status
            turn.failure = failure
            turn.standalone_question = question
            turn.evidence = [ref.model_dump() for ref in evidence]
            turn.context_evidence = [ref.model_dump() for ref in dependencies]
            turn.context_turn_ids = context_ids
            conversation.updated_at = now
            conversation.expires_at = now + RETENTION

    def _receipt(
        self,
        conversation: AskConversation,
        turn: AskTurn,
        answer: ConsoleQueryData,
        refs: tuple[EvidenceIdentity, ...],
    ) -> None:
        if self.receipts is None or turn.index_id is None or turn.result_json is None:
            return
        if len(answer.answer or "") > MAX_ANSWER:
            return
        answer.feedback_receipt = self.receipts.attest(
            admin_id=conversation.admin_id,
            trace_id=turn.trace_id,
            knowledge_base_id=conversation.knowledge_base_id,
            index_id=turn.index_id,
            digest=answer_digest(turn.question, answer.answer, answer.no_answer),
            evidence=list({ref.chunk_id: ref for ref in refs}.values()),
            citations=[citation.chunk_id for citation in answer.citations],
            retrieval_version=turn.result_json.get("retrieval_version"),
            embedding_model=turn.result_json.get("embedding_model"),
            answer_model=turn.result_json.get("answer_model"),
            document_ids=tuple(conversation.document_ids)
            if conversation.document_ids
            else None,
        )

    def _enabled(self) -> None:
        if not self.settings.ask_conversations_enabled:
            raise DocumentImportError("conversations_disabled", 409)

    @staticmethod
    def _ensure_alive(row: AskConversation) -> None:
        if row.deleted_at is not None or row.expires_at <= datetime.now(UTC):
            raise ResourceNotFoundError("conversation not found")

    @classmethod
    def _lock(cls, session: Session, id_: str) -> AskConversation:
        row = session.get(
            AskConversation, id_, with_for_update=True, populate_existing=True
        )
        if row is None:
            raise ResourceNotFoundError("conversation not found")
        cls._ensure_alive(row)
        return row


def purge_expired_conversations(session: Session, now: datetime) -> None:
    rows = session.scalars(
        select(AskConversation)
        .where(
            or_(
                AskConversation.deleted_at.is_not(None),
                AskConversation.expires_at <= now,
            )
        )
        .order_by(AskConversation.expires_at, AskConversation.id)
        .limit(100)
        .with_for_update(skip_locked=True)
    )
    for row in rows:
        session.delete(row)
