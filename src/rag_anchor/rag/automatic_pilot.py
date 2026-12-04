"""Approval-bound automatic splitting for a single selected local library."""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path
from time import monotonic
from typing import Literal

from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.api.exceptions import (
    DocumentImportError,
    ResourceNotFoundError,
)
from rag_anchor.config import Settings
from rag_anchor.db.models import KnowledgeBase, QueryPilotSettings
from rag_anchor.db.repositories import lock_knowledge_base
from rag_anchor.fingerprints import canonical_digest
from rag_anchor.generation.openai import openai_answer_configuration
from rag_anchor.generation.remote import build_answer_transport
from rag_anchor.providers.identity import model_service_key
from rag_anchor.rag.automatic_pilot_report import Approval, GateReport
from rag_anchor.rag.automatic_subqueries import (
    AUTOMATIC_SUBQUERY_VERSION,
    PLANNER_TIMEOUT_SECONDS,
    AutomaticSubqueryPlanner,
)
from rag_anchor.rag.db_retrieval import PgHybridRetriever
from rag_anchor.rag.hybrid_retrieval import HYBRID_RETRIEVER_VERSION
from rag_anchor.rag.models import QueryResult
from rag_anchor.rag.query import QueryService
from rag_anchor.rag.retrieval_models import AutomaticRetrieval
from rag_anchor.rag.subqueries import AUTOMATIC_TOP5_VERSION, split_explicit_questions
from rag_anchor.sources.cloud_access import require_retrieval_scope

logger = logging.getLogger("rag_anchor.rag.automatic_pilot")
MAX_REPORT_BYTES = 32 * 1024
REQUEST_BUDGET_SECONDS = 75.0


class PilotStatus(BaseModel):
    enabled: bool
    eligible: bool
    configured_enabled: bool
    epoch: int
    stage_version: str
    report_id: str | None
    policy_digest: str | None


class PilotChanged(Exception):
    """The candidate was revoked while processing the request."""


class AutomaticPilot:
    def __init__(
        self,
        settings: Settings,
        factory: sessionmaker[Session],
    ) -> None:
        self.settings = settings
        self.factory = factory
        self.approval = self._approval()
        self.policy_digest = (
            self.configuration_key(settings, self.approval.knowledge_base_id)
            if self.approval is not None
            else None
        )

    def _approval(self) -> Approval | None:
        settings = self.settings
        if (
            settings.answer_provider != "openai"
            or settings.embedding_provider != "openai"
            or len(settings.query_auto_split_kb_ids) != 1
            or not settings.query_auto_split_report
        ):
            return None
        try:
            configured = Approval.model_validate_json(
                settings.query_auto_split_approval
            )
            with Path(settings.query_auto_split_report).open("rb") as stream:
                report = stream.read(MAX_REPORT_BYTES + 1)
            if len(report) > MAX_REPORT_BYTES:
                return None
            approval = GateReport.model_validate_json(report).approval
        except (OSError, ValidationError):
            return None
        return (
            approval
            if approval == configured
            and approval.knowledge_base_id in settings.query_auto_split_kb_ids
            else None
        )

    @staticmethod
    def configuration_key(settings: Settings, kb_id: str) -> str:
        vocabulary: Literal["original", "kubernetes-v1"] = (
            "kubernetes-v1"
            if kb_id in settings.query_auto_split_kubernetes_kb_ids
            else "original"
        )
        planner = AutomaticSubqueryPlanner(
            settings.answer_model_key, lambda _: {}, vocabulary
        )
        return canonical_digest(
            [
                planner.configuration_key(),
                model_service_key(settings.answer_endpoint),
                settings.answer_version,
                openai_answer_configuration(),
                settings.embedding_provider,
                settings.embedding_model_key,
                settings.embedding_version,
                settings.embedding_dimensions,
                model_service_key(settings.embedding_endpoint),
                settings.embedding_remote_batch_size,
                settings.embedding_total_timeout_seconds,
                settings.answer_total_timeout_seconds,
                HYBRID_RETRIEVER_VERSION,
                f"batch-original-two:{AUTOMATIC_TOP5_VERSION}:reject-stale-v1",
                REQUEST_BUDGET_SECONDS,
            ]
        )

    def status(self, session: Session, library: KnowledgeBase) -> PilotStatus:
        row = session.get(QueryPilotSettings, library.id, populate_existing=True)
        approval = self.approval
        eligible = (
            approval is not None
            and approval.knowledge_base_id == library.id
            and self._approval() == approval
            and approval.policy_digest == self.policy_digest
            and approval.index_id == library.active_index_version_id
            and library.status == "active"
            and self._eligible_source(session, library.id)
        )
        return PilotStatus(
            enabled=bool(
                eligible
                and row is not None
                and row.enabled
                and row.stage_version == AUTOMATIC_SUBQUERY_VERSION
                and row.policy_digest == self.policy_digest
            ),
            eligible=eligible,
            configured_enabled=bool(row and row.enabled),
            epoch=row.epoch if row else 0,
            stage_version=AUTOMATIC_SUBQUERY_VERSION,
            report_id=approval.report_id if eligible and approval else None,
            policy_digest=self.policy_digest
            if approval and approval.knowledge_base_id == library.id
            else None,
        )

    def _eligible_source(self, session: Session, kb_id: str) -> bool:
        try:
            return require_retrieval_scope(session, self.settings, kb_id) is None
        except DocumentImportError as exc:
            if exc.status != 403:
                raise
            return False

    def configure(
        self, session: Session, kb_id: str, admin_id: str, enabled: bool, epoch: int
    ) -> PilotStatus:
        library = lock_knowledge_base(session, kb_id)
        if library is None:
            raise ResourceNotFoundError("knowledge base not found")
        current = self.status(session, library)
        if enabled and not current.eligible:
            raise DocumentImportError("pilot_gate_required", 409)
        if current.epoch != epoch:
            raise DocumentImportError("pilot_epoch_changed", 409)
        row = session.get(QueryPilotSettings, kb_id, with_for_update=True)
        if row is None:
            row = QueryPilotSettings(knowledge_base_id=kb_id, epoch=epoch)
            session.add(row)
        row.enabled = enabled
        row.epoch = epoch + 1
        row.stage_version = AUTOMATIC_SUBQUERY_VERSION
        row.policy_digest = self.policy_digest if enabled else None
        row.updated_by = admin_id
        session.flush()
        return self.status(session, library)

    def run(
        self, service: QueryService, question: str, top_k: int, kb_id: str | None
    ) -> QueryResult:
        started = monotonic()
        kb_id = kb_id or service.default_knowledge_base_id
        approval = self.approval
        retriever = service.retriever

        def baseline() -> QueryResult:
            return service.query(
                question, top_k, knowledge_base_id=kb_id, subquery_pilot=True
            )

        if (
            approval is None
            or approval.knowledge_base_id != kb_id
            or top_k != 5
            or not 20 <= len(question.strip()) <= 400
            or split_explicit_questions(question)
            or not isinstance(retriever, PgHybridRetriever)
        ):
            return baseline()
        budget = (
            self.settings.embedding_total_timeout_seconds
            + self.settings.answer_total_timeout_seconds
        )
        if budget + PLANNER_TIMEOUT_SECONDS >= REQUEST_BUDGET_SECONDS:
            return baseline()
        try:
            with self.factory() as session:
                library = session.get(KnowledgeBase, kb_id)
                snapshot = (
                    self.status(session, library) if library is not None else None
                )
        except SQLAlchemyError:
            snapshot = None
        if snapshot is None or not snapshot.enabled:
            return baseline()

        def check(current_kb: str, index_id: str, chunk_ids: tuple[str, ...]) -> None:
            def require_epoch(session: Session, library: KnowledgeBase) -> None:
                state = self.status(session, library)
                if not state.enabled or state.epoch != snapshot.epoch:
                    raise PilotChanged()

            retriever.confirm_pilot_snapshot(
                current_kb, index_id, chunk_ids, check_policy=require_epoch
            )

        vocabulary: Literal["original", "kubernetes-v1"] = (
            "kubernetes-v1"
            if kb_id in self.settings.query_auto_split_kubernetes_kb_ids
            else "original"
        )
        transport = build_answer_transport(self.settings)
        try:
            transport.total_timeout_seconds = min(
                transport.total_timeout_seconds, PLANNER_TIMEOUT_SECONDS
            )
            plan = AutomaticSubqueryPlanner(
                self.settings.answer_model_key, transport.post_json, vocabulary
            ).plan(question)
        finally:
            transport.close()
        try:
            result = service.query(
                question,
                top_k,
                knowledge_base_id=kb_id,
                automatic_retrieval=AutomaticRetrieval(approval.index_id, plan.queries),
                confirm_automatic=check,
            )
            fallback = plan.status if plan.status not in {"direct", "split"} else None
            if plan.queries and result.retrieval_query_count == 1:
                fallback = "batch_unavailable"
        except PilotChanged:
            if monotonic() - started + budget >= REQUEST_BUDGET_SECONDS:
                raise DocumentImportError("pilot_retry_required", 503) from None
            result = baseline()
            fallback = "pilot_changed"
        logger.info(
            "automatic_subquery_completed",
            extra={
                "stage_version": AUTOMATIC_SUBQUERY_VERSION,
                "knowledge_base_id": kb_id,
                "index_id": result.index_version_id,
                "planner_latency_ms": plan.latency_ms,
                "retrieval_query_count": result.retrieval_query_count,
                "fallback": fallback,
                "no_answer": result.no_answer,
            },
        )
        return replace(result, planner_latency_ms=plan.latency_ms)
