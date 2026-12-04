"""Enumerate, verify, stage and publish one approved Wiki scope."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.config import Settings
from rag_anchor.db.models import (
    CloudDocumentSource,
    CloudSyncRunItem,
    CloudSyncSchedule,
    Document,
    DocumentRetirement,
    DocumentRevision,
    DocumentRevisionInput,
    Job,
    SyncRun,
)
from rag_anchor.db.repositories import (
    SqlAlchemyKnowledgeBaseChunkConfigRepository,
    lock_knowledge_base,
)
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.documents.models import ChunkDraft, ParsedDocument
from rag_anchor.embeddings.indexing import CloudIndexPublication, DefaultIndexingService
from rag_anchor.fingerprints import canonical_digest
from rag_anchor.jobs.lease import ExecutionContext
from rag_anchor.jobs.retry import PermanentJobError, RetryableJobError
from rag_anchor.sources.cloud_access import (
    RECHECK_INTERVAL,
    ApprovedBinding,
    approved_binding,
    current_source,
    epoch,
    retire_source,
    still_current,
)
from rag_anchor.sources.cloud_directory import (
    DirectoryScan,
    WikiDirectory,
    scan_directory,
)
from rag_anchor.sources.cloud_docs import (
    CLOUD_SOURCE_TYPE,
    CloudSnapshot,
    CloudSourceError,
    CloudTarget,
    WikiCursorRejected,
)
from rag_anchor.uploads.binary import BinaryParseError, make_document_preview


class CloudSyncExecution:
    def __init__(
        self,
        session: Session,
        settings: Settings,
        execution: ExecutionContext,
        scope: ApprovedBinding,
        run_id: str,
    ) -> None:
        self.session = session
        self.settings = settings
        self.execution = execution
        self.scope = scope
        self.kb_id = scope.approval.knowledge_base_id
        self.run_id = run_id

    def run(self) -> None:
        session = self.session
        run = session.get_one(SyncRun, self.run_id)
        checkpoint = dict(run.checkpoint_json or {})
        progress = checkpoint.get("directory")
        complete = bool(checkpoint.get("scan_complete"))
        adopt = checkpoint.get("adopt_existing") is True
        session.rollback()
        if complete:
            directory = DirectoryScan.model_validate(progress)
        else:
            resume = DirectoryScan.model_validate(progress) if progress else None
            # Older retries persisted an empty scan instead of an absent scan.
            if resume is not None and resume.pages == 0:
                resume = None
            try:
                with self.settings.cloud_docs_factory(
                    self.scope.config,
                    self.scope.approval,
                    checkpoint=self.execution.checkpoint,
                    total_seconds=180,
                ) as client:
                    if not isinstance(client, WikiDirectory):
                        raise PermanentJobError("cloud_sync_directory_unavailable")
                    directory = scan_directory(
                        client,
                        self.scope.approval,
                        resume=resume,
                        checkpoint=lambda state: self._save_directory(
                            state, complete=False
                        ),
                    )
            except WikiCursorRejected:
                self._clear_directory()
                raise
            self._save_directory(directory, complete=True)

        retry = False
        for target in directory.targets.values():
            try:
                self._synchronize_target(target, adopt)
            except CloudSourceError as exc:
                session.rollback()
                if exc.retry_after is not None or exc.reason == "source_access_revoked":
                    raise
                retry |= exc.reason in {"source_unavailable", "source_changed"}
                self._mark_item(target, "failed", exc.reason)
        for target in self._missing_targets(directory):
            try:
                self._refresh_missing(target)
            except CloudSourceError as exc:
                session.rollback()
                if exc.retry_after is not None:
                    raise
                retry = True
                self._mark_item(target, "failed", exc.reason)

        self._cleanup_index()
        if retry:
            raise RetryableJobError("cloud_sync_incomplete")
        self._complete(directory.skipped)

    def _locked_run(self) -> SyncRun:
        library = lock_knowledge_base(self.session, self.kb_id)
        current = approved_binding(self.session, self.settings, self.kb_id)
        if library is None or library.status != "active" or current != self.scope:
            raise CloudSourceError("source_access_revoked")
        row = self.session.get(CloudSyncSchedule, self.scope.id, with_for_update=True)
        if row is None or row.approval_key != self.scope.key:
            raise CloudSourceError("source_access_revoked")
        self.execution.lock_claim(self.session)
        return self.session.get_one(
            SyncRun, self.run_id, with_for_update=True, populate_existing=True
        )

    def _publication_fence(self) -> None:
        self._locked_run()

    def _clear_directory(self) -> None:
        run = self._locked_run()
        checkpoint = dict(run.checkpoint_json or {})
        checkpoint.pop("directory", None)
        run.checkpoint_json = {**checkpoint, "scan_complete": False}
        self.session.commit()

    def _save_directory(self, directory: DirectoryScan, *, complete: bool) -> None:
        run = self._locked_run()
        run.checkpoint_json = {
            **(run.checkpoint_json or {}),
            "directory": directory.model_dump(mode="json"),
            "scan_complete": complete,
        }
        self.session.commit()

    def _item(self, target: CloudTarget) -> CloudSyncRunItem:
        item = self.session.get(
            CloudSyncRunItem, (self.run_id, target.object_id), populate_existing=True
        )
        if item is None:
            item = CloudSyncRunItem(
                run_id=self.run_id,
                object_id=target.object_id,
                document_id=self.scope.document_id(target),
                source_generation=0,
                status="pending",
            )
            self.session.add(item)
        return item

    def _mark_item(self, target: CloudTarget, status: str, reason: str) -> None:
        self._locked_run()
        item = self._item(target)
        item.status = status
        item.phase_reason = reason
        self.session.commit()

    def _synchronize_target(self, target: CloudTarget, adopt: bool) -> None:
        session = self.session
        document_id = self.scope.document_id(target)
        source = current_source(session, document_id)
        generation = epoch(source)
        document = session.get(Document, document_id, populate_existing=True)
        active = document.active_revision_id if document else None
        tracked = (
            source is not None
            and self.scope.matches(source)
            and source.sync_managed_at is not None
        )
        item = session.get(CloudSyncRunItem, (self.run_id, target.object_id))
        if item is not None and item.status in {
            "published",
            "unchanged",
            "skipped",
            "retired",
        }:
            session.rollback()
            return
        if session.get(DocumentRetirement, document_id) is not None or (
            source is not None and not tracked and not adopt
        ):
            session.rollback()
            self._mark_item(target, "skipped", "retired_or_unmanaged")
            return
        staged_id = (
            item.revision_id
            if item is not None
            and item.source_generation == generation
            and item.base_active_revision_id == active
            else None
        )
        session.rollback()

        try:
            with self.settings.cloud_docs_factory(
                self.scope.config,
                self.scope.approval,
                checkpoint=self.execution.checkpoint,
            ) as client:
                revision, _ = client.inspect(target)
                if self._unchanged(target, generation, active, revision):
                    return
                if staged_id is not None and self._staged_is_current(
                    staged_id, revision, target
                ):
                    candidate_id = staged_id
                else:
                    snapshot = client.read(target)
                    candidate_id = self._stage(target, snapshot, generation, active)
                    revision = snapshot.revision
        except CloudSourceError as exc:
            session.rollback()
            if exc.reason != "source_access_revoked":
                raise
            self._retire(target, generation)
            return
        if candidate_id is not None:
            self._publish(target, candidate_id, generation, active, revision)

    def _staged_is_current(
        self, candidate: str, remote: int, target: CloudTarget
    ) -> bool:
        session = self.session
        revision = session.get(DocumentRevision, candidate)
        item = session.get(CloudSyncRunItem, (self.run_id, target.object_id))
        result = (
            revision is not None
            and revision.status == "cloud_sync_ready"
            and item is not None
            and item.remote_revision == remote
        )
        session.rollback()
        return result

    def _require_source(
        self, document_id: str, generation: int, active: str | None
    ) -> None:
        if not still_current(
            self.session, self.settings, self.scope, document_id, generation
        ):
            raise CloudSourceError("source_changed")
        document = self.session.get(Document, document_id, populate_existing=True)
        if (
            document.active_revision_id if document else None
        ) != active or self.session.get(
            DocumentRetirement, document_id, populate_existing=True
        ) is not None:
            raise CloudSourceError("source_changed")

    def _unchanged(
        self, target: CloudTarget, generation: int, active: str | None, remote: int
    ) -> bool:
        if active is None:
            return False
        document_id = self.scope.document_id(target)
        session = self.session
        source = current_source(session, document_id)
        local = session.get(DocumentRevisionInput, active)
        verified = (
            source is not None
            and source.allowed
            and self.scope.matches(source)
            and source.node_id == target.node_id
            and local is not None
            and local.cloud_approval_key == self.scope.key
            and (
                local.cloud_source_revision == remote
                or (
                    source.sync_active_revision_id == active
                    and source.sync_remote_revision == remote
                )
            )
        )
        session.rollback()
        if not verified:
            return False
        self._locked_run()
        self._require_source(document_id, generation, active)
        self._mark_unchanged(target, active, remote)
        session.commit()
        return True

    def _mark_unchanged(self, target: CloudTarget, active_id: str, remote: int) -> None:
        source = current_source(self.session, self.scope.document_id(target))
        assert source is not None
        now = datetime.now(UTC)
        source.sync_managed_at = source.sync_managed_at or now
        source.sync_active_revision_id = active_id
        source.sync_remote_revision = remote
        source.generation += 1
        source.last_checked_at = now
        source.next_check_at = now + RECHECK_INTERVAL
        item = self._item(target)
        item.status = "unchanged"
        item.revision_id = active_id
        item.remote_revision = remote
        item.source_generation = source.generation

    def _stage(
        self,
        target: CloudTarget,
        snapshot: CloudSnapshot,
        generation: int,
        active: str | None,
    ) -> str | None:
        session = self.session
        document_id = self.scope.document_id(target)
        # Normalize and chunk before acquiring the publication locks.
        cfg = SqlAlchemyKnowledgeBaseChunkConfigRepository(session).get(self.kb_id)
        config = cfg.config if cfg is not None else self.settings.chunk_config()
        session.rollback()
        try:
            preview = make_document_preview(
                import_id=self.run_id,
                title=snapshot.title,
                chunk_config=config.to_json_dict(),
                sections=snapshot.sections,
                parser_version="cloud_docs:1",
                warnings=list(snapshot.warnings),
            )
        except BinaryParseError:
            raise CloudSourceError("parse_limit") from None
        sections = [item.model_dump(mode="json") for item in preview.sections]
        raw = json.dumps(sections, ensure_ascii=False, separators=(",", ":")).encode()
        parsed = ParsedDocument(
            external_id=self.scope.external_id(target),
            title=snapshot.title,
            source_url=target.url,
            sections=snapshot.sections,
            content_hash=preview.content_hash,
            metadata={},
        )
        ingestion = DefaultIngestionService.create(session, config)
        drafts = tuple(
            ChunkDraft(
                chunk.position,
                chunk.content,
                chunk.heading_path,
                chunk.token_count,
                chunk.metadata,
                chunk.source_location,
            )
            for chunk in preview.chunks
        )
        self._locked_run()
        self._require_source(document_id, generation, active)
        prior = session.get(DocumentRevision, active) if active else None
        source = current_source(session, document_id)
        if (
            prior is not None
            and prior.content_hash == parsed.content_hash
            and prior.chunk_config_hash == config.stable_hash()
            and source is not None
            and source.allowed
            and self.scope.matches(source)
            and source.node_id == target.node_id
        ):
            self._mark_unchanged(target, prior.id, snapshot.revision)
            session.commit()
            return None
        old = session.get(Document, document_id)
        candidate = ParsedDocument(
            external_id=parsed.external_id,
            title=old.title if old is not None else parsed.title,
            source_url=parsed.source_url,
            sections=parsed.sections,
            content_hash=parsed.content_hash,
            metadata=parsed.metadata,
        )
        staged = ingestion.persist_prepared(
            self.kb_id,
            source_type=CLOUD_SOURCE_TYPE,
            source_url=old.source_url
            if old is not None and old.source_url
            else target.url,
            source_updated_at=None,
            parsed=candidate,
            drafts=drafts,
            new_revision_id=uuid4().hex,
        )
        row = session.get_one(DocumentRevision, staged.revision_id)
        row.status = "cloud_sync_ready"
        session.add(
            DocumentRevisionInput(
                revision_id=row.id,
                file_format="cloud",
                content_bytes=raw,
                source_digest=canonical_digest(sections),
                parser_version="cloud_docs:1",
                normalized_json={
                    "content_hash": parsed.content_hash,
                    "sections": sections,
                    "title": snapshot.title,
                },
                cloud_approval_key=self.scope.key,
                cloud_source_revision=snapshot.revision,
            )
        )
        item = self._item(target)
        item.status = "staged"
        item.revision_id = row.id
        item.base_active_revision_id = active
        item.remote_revision = snapshot.revision
        item.source_generation = generation
        session.commit()
        return row.id

    def _publish(
        self,
        target: CloudTarget,
        candidate: str,
        generation: int,
        active: str | None,
        remote: int,
    ) -> None:
        session = self.session
        document_id = self.scope.document_id(target)

        def verify() -> None:
            with self.settings.cloud_docs_factory(
                self.scope.config,
                self.scope.approval,
                checkpoint=self.execution.checkpoint,
            ) as adapter:
                revision, _ = adapter.inspect(target)
                if revision != remote:
                    raise CloudSourceError("source_changed")

        def apply() -> tuple[int, str]:
            self._require_source(document_id, generation, active)
            revision = session.get_one(
                DocumentRevision, candidate, populate_existing=True
            )
            item = self._item(target)
            if (
                revision.status != "cloud_sync_ready"
                or item.revision_id != candidate
                or item.base_active_revision_id != active
                or item.remote_revision != remote
            ):
                raise CloudSourceError("source_changed")
            revision.status = "ready"
            source = current_source(session, document_id)
            if source is None:
                source = CloudDocumentSource(document_id=document_id, generation=0)
                session.add(source)
            now = datetime.now(UTC)
            source.generation += 1
            source.binding_id = self.scope.id
            source.approval_key = self.scope.key
            source.object_id = target.object_id
            source.node_id = target.node_id
            source.remote_revision = remote
            source.allowed = True
            source.revoked_at = None
            source.last_checked_at = now
            source.next_check_at = now + RECHECK_INTERVAL
            source.check_outcome = "allowed"
            source.check_job_id = None
            source.sync_managed_at = source.sync_managed_at or now
            source.sync_active_revision_id = candidate
            source.sync_remote_revision = remote
            document = session.get_one(Document, document_id)
            document.source_url = target.url
            stored = session.get_one(DocumentRevisionInput, candidate)
            document.title = stored.normalized_json["title"]
            session.flush()
            return source.generation, self.scope.key

        try:
            result = DefaultIndexingService.create(
                session, settings=self.settings
            ).build_index(
                self.kb_id,
                progress_callback=self.execution.checkpoint,
                before_publish=self._publication_fence,
                cloud_publication=CloudIndexPublication(
                    document_id, candidate, verify, apply
                ),
            )
        except CloudSourceError as exc:
            session.rollback()
            if exc.reason == "source_access_revoked":
                self._retire(target, generation)
                return
            raise
        item = self._item(target)
        item.status = "published"
        item.index_version_id = result.index_version_id
        item.phase_reason = None
        session.commit()

    def _missing_targets(self, directory: DirectoryScan) -> tuple[CloudTarget, ...]:
        excluded = set(directory.targets)
        sources = self.session.scalars(
            select(CloudDocumentSource).where(
                CloudDocumentSource.binding_id == self.scope.id,
                CloudDocumentSource.approval_key == self.scope.key,
                CloudDocumentSource.allowed,
                CloudDocumentSource.sync_managed_at.is_not(None),
            )
        ).all()
        targets = tuple(
            self.scope.target(source)
            for source in sources
            if source.object_id not in excluded
        )
        self.session.rollback()
        return targets

    def _refresh_missing(self, target: CloudTarget) -> None:
        generation = epoch(current_source(self.session, self.scope.document_id(target)))
        self.session.rollback()
        with self.settings.cloud_docs_factory(
            self.scope.config,
            self.scope.approval,
            checkpoint=self.execution.checkpoint,
        ) as adapter:
            try:
                adapter.inspect(target)
            except CloudSourceError as exc:
                if exc.reason != "source_access_revoked":
                    raise
                self._retire(target, generation)
                return
        self._mark_item(target, "skipped", "still_accessible")

    def _retire(self, target: CloudTarget, generation: int) -> None:
        run = self._locked_run()
        document_id = self.scope.document_id(target)
        if not still_current(
            self.session, self.settings, self.scope, document_id, generation
        ):
            raise CloudSourceError("source_changed")
        source = current_source(self.session, document_id)
        if (
            source is not None
            and self.scope.matches(source)
            and source.node_id == target.node_id
        ):
            retire_source(self.session, source, datetime.now(UTC))
            run.checkpoint_json = {**(run.checkpoint_json or {}), "cleanup_index": True}
        item = self._item(target)
        item.status = "retired"
        item.phase_reason = "source_access_revoked"
        self.session.commit()

    def _cleanup_index(self) -> None:
        run = self.session.get_one(SyncRun, self.run_id)
        needed = (run.checkpoint_json or {}).get("cleanup_index") is True
        self.session.rollback()
        if not needed:
            return
        DefaultIndexingService.create(self.session, settings=self.settings).build_index(
            self.kb_id,
            progress_callback=self.execution.checkpoint,
            before_publish=self._publication_fence,
            active_only=True,
        )
        locked = self._locked_run()
        locked.checkpoint_json = {
            **(locked.checkpoint_json or {}),
            "cleanup_index": False,
        }
        self.session.commit()

    def _complete(self, skipped: int) -> None:
        run = self._locked_run()
        items = self.session.scalars(
            select(CloudSyncRunItem).where(
                CloudSyncRunItem.run_id == run.id,
            )
        ).all()
        run.success_count = sum(
            item.status in {"published", "retired"} for item in items
        )
        run.skip_count = skipped + sum(
            item.status in {"unchanged", "skipped"} for item in items
        )
        run.fail_count = sum(item.status == "failed" for item in items)
        if run.fail_count:
            raise PermanentJobError("cloud_sync_partial")
        run.status = "succeeded"
        run.finished_at = datetime.now(UTC)
        row = self.session.get_one(CloudSyncSchedule, self.scope.id)
        row.last_success_at = run.finished_at
        job = self.execution.lock_claim(self.session)
        job.result_json = {
            "success_count": run.success_count,
            "skip_count": run.skip_count,
            "fail_count": run.fail_count,
        }
        self.session.flush()


def run_cloud_sync(
    session: Session, job: Job, settings: Settings, execution: ExecutionContext | None
) -> None:
    payload = job.payload_json or {}
    run_id = payload.get("run_id")
    scope = approved_binding(session, settings, job.knowledge_base_id)
    if (
        not settings.cloud_sync_enabled
        or execution is None
        or scope is None
        or scope.key != payload.get("approval_key")
        or scope.id != payload.get("binding_id")
        or not isinstance(run_id, str)
    ):
        raise PermanentJobError("cloud_sync_scope_unavailable")
    work = CloudSyncExecution(session, settings, execution, scope, run_id)
    try:
        work.run()
    except CloudSourceError as exc:
        session.rollback()
        # Preserve remote rate limiting even after the attempt becomes terminal.
        now = datetime.now(UTC)
        with execution.session_factory.begin() as store:
            lock_knowledge_base(store, scope.approval.knowledge_base_id)
            schedule = store.get(CloudSyncSchedule, scope.id, with_for_update=True)
            if schedule is not None and schedule.approval_key == scope.key:
                execution.lock_claim(store)
                if exc.retry_after is not None:
                    blocked_until = max(schedule.blocked_until or now, exc.retry_after)
                    schedule.blocked_until = blocked_until
                    schedule.paused_reason = "cloud_sync_rate_limited"
                    if blocked_until > now + timedelta(hours=24):
                        schedule.enabled = False
                elif exc.reason == "source_access_revoked":
                    schedule.paused_reason = "source_access_revoked"
                    schedule.enabled = False
        raise
