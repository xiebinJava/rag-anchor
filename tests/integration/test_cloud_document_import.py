"""Exercise link imports, access rechecks and the query boundary via the application."""

from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from httpx import Client
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.app import create_app
from rag_anchor.config import Settings, get_settings
from rag_anchor.db.models import CloudDocumentSource, Document, DocumentRevision, Job
from rag_anchor.db.repositories import SqlAlchemyDocumentRepository
from rag_anchor.documents import chunking
from rag_anchor.documents.models import DocumentSection
from rag_anchor.embeddings.fake import FakeEmbeddingProvider
from rag_anchor.embeddings.indexing import (
    DefaultIndexingService,
    StaleIndexSnapshotError,
)
from rag_anchor.generation.fake import FakeAnswerGenerator
from rag_anchor.generation.models import AnswerRequest, GeneratedAnswer
from rag_anchor.jobs.cloud_recheck import enqueue_due_cloud_rechecks
from rag_anchor.jobs.models import KIND_RECHECK_CLOUD_DOCS
from rag_anchor.jobs.queue import touch_worker_heartbeat
from rag_anchor.jobs.worker import JobWorker
from rag_anchor.rag.db_retrieval import PgHybridRetriever
from rag_anchor.rag.retrieval_models import RetrievalRequest, RetrievalResult
from rag_anchor.sources.cloud_directory import WikiNode, WikiPage
from rag_anchor.sources.cloud_docs import (
    CloudDocsAdapter,
    CloudSnapshot,
    CloudSourceError,
    CloudTarget,
)
from rag_anchor.sources.cloud_docs_config import CloudApproval, CloudDocsSettings
from rag_anchor.uploads import binary

IMPORTS = "/api/v1/admin/document-imports"
KB = "/api/v1/admin/knowledge-bases/default"
GROUP_GATE = {"x-rag-anchor-cloud-gateway": "synthetic-gateway-fixture-key-9f4acc"}
PROBE = "syncpoint-synthetic-374"


@dataclass
class Remote:
    revision: int = 1
    text: str = f"Baseline content contains {PROBE}."
    outcome: str = "allowed"
    before_inspect: Callable[[], None] | None = None
    heading_path: tuple[str, ...] = ()
    reads: int = 0
    listing_unavailable: bool = False

    def resolve(self, url: str) -> CloudTarget:
        if url.endswith("/unapproved") or self.outcome == "moved":
            raise CloudSourceError("source_out_of_scope")
        return CloudTarget(
            node_id="wiki-node",
            object_id="object",
            url="https://share.example.test/wiki/wiki-node",
        )

    def inspect(self, target: CloudTarget) -> tuple[int, str]:
        assert target.object_id == "object"
        if self.before_inspect is not None:
            self.before_inspect()
        if self.outcome in ("denied", "moved"):
            raise CloudSourceError("source_access_revoked")
        if self.outcome == "unavailable":
            raise CloudSourceError("source_unavailable")
        return self.revision, "Synthetic cloud document"

    def wiki_root(self) -> WikiNode:
        return WikiNode("123", "root", "container", "folder", "origin", None, True)

    def wiki_children(self, parent: str | None, cursor: str | None) -> WikiPage:
        assert parent == "root" and cursor is None
        if self.listing_unavailable:
            raise CloudSourceError("source_unavailable")
        if self.outcome == "moved":
            return WikiPage((), None)
        return WikiPage(
            (WikiNode("123", "wiki-node", "object", "docx", "origin", "root", False),),
            None,
        )

    def read(self, target: CloudTarget) -> CloudSnapshot:
        self.reads += 1
        revision, title = self.inspect(target)
        return CloudSnapshot(
            revision,
            title,
            (
                DocumentSection(
                    self.heading_path,
                    self.text,
                    source_location={"kind": "cloud_docs", "block_ids": ["block"]},
                ),
            ),
            (),
        )


@dataclass
class Scenario:
    client: Client
    headers: dict[str, str]
    settings: Settings
    factory: sessionmaker[Session]
    remote: Remote
    binding_id: str = ""

    def bind(self, root: str = "root", *, active: bool = True) -> str:
        result = self.client.put(
            f"{KB}/source-bindings",
            headers=self.headers,
            json={
                "bindings": [
                    {
                        "source_type": "cloud_docs",
                        "source_space_id": "123",
                        "source_root_id": root,
                        "enabled": active,
                    }
                ]
            },
        )
        assert result.status_code == 200, result.json()
        return cast(str, result.json()["data"][0]["id"])

    def capabilities(self) -> list[dict[str, object]]:
        result = self.client.get(
            f"{IMPORTS}/capabilities?knowledge_base_id=default", headers=self.headers
        )
        assert result.status_code == 200
        return cast(list[dict[str, object]], result.json()["data"]["link_bindings"])

    def queue(self, key: str, link: str, status: int = 202) -> dict[str, Any]:
        result = self.client.post(
            f"{IMPORTS}/link",
            headers=self.headers,
            json={
                "knowledge_base_id": "default",
                "binding_id": self.binding_id,
                "url": link,
                "request_key": key,
            },
        )
        assert result.status_code == status, result.json()
        return result.json()["data"]

    def worker(self) -> None:
        assert JobWorker(self.factory, self.settings, "cloud-fixture-worker").run_once()

    def ready(self, key: str, path: str = "wiki/wiki-node") -> tuple[str, str]:
        queued = self.queue(key, f"https://share.example.test/{path}")
        root = f"{IMPORTS}/{queued['import_id']}"
        self.worker()
        result = self.client.get(root, headers=self.headers)
        assert result.status_code == 200, result.json()
        assert result.json()["data"]["status"] == "preview_ready", result.json()
        return root, cast(str, result.json()["data"]["preview_fingerprint"])

    def commit(self, root: str, fingerprint: str, status: int = 200) -> dict[str, Any]:
        result = self.client.post(
            f"{root}/commit",
            headers=self.headers,
            json={"preview_fingerprint": fingerprint},
        )
        assert result.status_code == status, result.json()
        return result.json()["data"]

    def publish(self) -> str:
        queued = self.client.post(f"{KB}/reindex", headers=self.headers)
        assert queued.status_code == 202, queued.json()
        self.worker()
        return cast(str, queued.json()["data"]["id"])


@pytest.fixture
def scenario(
    db_session: Session,
    session_factory: sessionmaker[Session],
) -> Scenario:
    del db_session
    approval = CloudApproval(
        "default",
        "synthetic",
        "share.example.test",
        "123",
        "root",
        "fixture-group",
        ("docx", "wiki"),
    )
    config = CloudDocsSettings(
        "https://api.example.test",
        "fixture-app",
        "fixture-secret",
        GROUP_GATE["x-rag-anchor-cloud-gateway"],
        (approval,),
    )
    remote = Remote()

    @contextmanager
    def open_cloud_docs(
        _config: CloudDocsSettings,
        _approval: CloudApproval,
        *,
        checkpoint: Callable[[], None] | None = None,
        total_seconds: float = 60,
    ) -> Generator[CloudDocsAdapter, None, None]:
        del checkpoint, total_seconds
        yield remote

    settings = replace(
        get_settings(),
        document_imports_enabled=True,
        cloud_docs=config,
        jobs_sync=False,
        cloud_docs_factory=open_cloud_docs,
    )
    client = cast(
        Client,
        TestClient(create_app(settings=settings, session_factory=session_factory)),
    )
    login = client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "cloud-fixture", "password": "local-admin-pass-1"},
    )
    assert login.status_code == 200
    s = Scenario(
        client,
        {"Authorization": f"Bearer {login.json()['data']['token']}"},
        settings,
        session_factory,
        remote,
    )
    assert s.capabilities() == []
    s.binding_id = s.bind()
    assert s.capabilities() == []
    assert not JobWorker(session_factory, settings, "cloud-fixture-worker").run_once()
    return s


def test_link_capabilities_are_scoped_and_requests_are_idempotent(
    scenario: Scenario,
) -> None:
    s = scenario
    assert s.capabilities() == [
        {"binding_id": s.binding_id, "link_types": ["docx", "wiki"]}
    ]
    link = "https://share.example.test/wiki/wiki-node"
    pending = s.queue("repeat", link + "?private=discard#fragment")
    assert s.queue("repeat", link) == pending
    assert (
        s.queue("repeat", "https://share.example.test/docx/object", 409)["reason"]
        == "request_key_conflict"
    )
    s.queue("untrusted", "https://outside.example.test/wiki/wiki-node", 422)
    assert s.bind() == s.binding_id
    s.worker()
    root = f"{IMPORTS}/{pending['import_id']}"
    chunks = s.client.get(root + "/chunks", headers=s.headers)
    assert chunks.json()["data"]["items"][0]["source_location"] == {
        "kind": "cloud_docs",
        "block_ids": ["block"],
    }
    assert s.client.get(root, headers=s.headers).json()["data"]["source_url"] == link
    s.bind("different-root")
    assert s.capabilities() == []
    assert s.client.get(root + "/chunks", headers=s.headers).status_code == 403


def test_alias_reimport_and_publication_preserve_active_until_confirmed_update(
    scenario: Scenario,
) -> None:
    s = scenario
    original = s.commit(*s.ready("first", "docx/object"))
    s.publish()
    root, fingerprint = s.ready("wiki-alias")
    alias = s.commit(root, fingerprint)
    assert original == alias == s.commit(root, fingerprint)
    query = {"question": PROBE, "top_k": 4}
    assert s.client.post("/api/v1/query", json=query).status_code == 403
    without_connector = cast(
        Client,
        TestClient(
            create_app(
                settings=replace(s.settings, cloud_docs=None),
                session_factory=s.factory,
            )
        ),
    )
    assert (
        without_connector.post(
            "/api/v1/query", headers=GROUP_GATE, json=query
        ).status_code
        == 403
    )
    denied_inspection = without_connector.post(
        "/api/v1/admin/retrieval/inspect", headers=s.headers, json=query
    )
    assert denied_inspection.status_code == 403
    assert PROBE not in denied_inspection.text

    answer = s.client.post("/api/v1/query", headers=GROUP_GATE, json=query)
    assert answer.status_code == 200, answer.json()
    assert (
        answer.json()["data"]["citations"][0]["source_url"]
        == "https://share.example.test/wiki/wiki-node"
    )
    s.remote.revision = 2
    s.remote.text = "New version B."
    new = s.commit(*s.ready("new"))
    assert new["document_id"] == original["document_id"]
    assert new["revision_id"] != original["revision_id"]
    with s.factory() as session:
        document = session.get(Document, original["document_id"])
        assert document and document.active_revision_id == original["revision_id"]
    s.remote.revision = 3
    s.remote.text = f"Baseline content contains {PROBE}."
    restored = s.commit(*s.ready("restored"))
    assert restored == original
    s.publish()
    with s.factory() as session:
        a = session.get(DocumentRevision, original["revision_id"])
        b = session.get(DocumentRevision, new["revision_id"])
        assert a and a.status == "active"
        assert b and b.status == "inactive"


def test_changed_or_revoked_preview_is_rejected_and_cannot_leak_history(
    scenario: Scenario,
) -> None:
    s = scenario
    original = s.commit(*s.ready("first"))
    s.publish()
    root, fingerprint = s.ready("changed")
    s.remote.revision = 2
    assert s.commit(root, fingerprint, 409)["reason"] == "source_changed"
    fresh_root, fresh_fingerprint = s.ready("revoked")
    s.remote.outcome = "denied"
    assert (
        s.commit(fresh_root, fresh_fingerprint, 403)["reason"]
        == "source_access_revoked"
    )
    history = s.client.get(
        f"/api/v1/admin/revisions/{original['revision_id']}/chunks",
        headers=s.headers,
    )
    assert history.status_code == 403
    assert PROBE not in history.text
    with s.factory() as session:
        revision = session.get(DocumentRevision, original["revision_id"])
        assert revision and revision.status == "inactive"
    s.remote.outcome = "allowed"
    restored = s.commit(*s.ready("reauthorize"))
    assert restored == original
    with s.factory() as session:
        revision = session.get(DocumentRevision, restored["revision_id"])
        assert revision and revision.status == "ready"


def test_transient_recheck_preserves_active_and_stops_new_publication(
    scenario: Scenario,
) -> None:
    s = scenario
    first = s.commit(*s.ready("first"))
    s.publish()
    s.remote.revision = 2
    s.remote.text = "Pending newer version."
    second = s.commit(*s.ready("second"))
    s.remote.outcome = "unavailable"
    job_id = s.publish()
    with s.factory() as session, session.begin():
        ready = session.get(DocumentRevision, second["revision_id"])
        job = session.get(Job, job_id)
        assert ready and ready.status == "ready"
        assert job and job.status == "failed"
        session.execute(
            update(CloudDocumentSource).values(
                next_check_at=datetime.now(UTC) - timedelta(seconds=1)
            )
        )
    with s.factory() as session, session.begin():
        assert enqueue_due_cloud_rechecks(session, s.settings, datetime.now(UTC)) == 1
        assert enqueue_due_cloud_rechecks(session, s.settings, datetime.now(UTC)) == 0
    wrong_worker = JobWorker(
        s.factory, replace(s.settings, cloud_docs=None), "file-only-worker"
    )
    assert not wrong_worker.run_once()
    s.worker()
    query = {"question": PROBE, "top_k": 4}
    available = s.client.post("/api/v1/query", headers=GROUP_GATE, json=query)
    assert available.status_code == 200, available.json()
    assert (
        available.json()["data"]["citations"][0]["document_id"] == first["document_id"]
    )
    with s.factory() as session, session.begin():
        source = session.get(CloudDocumentSource, first["document_id"])
        assert source and source.allowed and source.check_outcome == "unavailable"
        source.next_check_at = datetime.now(UTC) - timedelta(seconds=1)
    s.remote.outcome = "denied"
    s.worker()
    with s.factory() as session:
        source = session.get(CloudDocumentSource, first["document_id"])
        rechecks = session.scalars(
            select(Job).where(Job.kind == KIND_RECHECK_CLOUD_DOCS)
        ).all()
        assert len(rechecks) == 2
        assert [
            job.result_json for job in sorted(rechecks, key=lambda j: j.created_at)
        ] == [
            {"success_count": 0, "skip_count": 0, "fail_count": 1},
            {"success_count": 1, "skip_count": 0, "fail_count": 0},
        ]
        assert source and not source.allowed and source.check_outcome == "revoked"
        revisions = session.scalars(
            select(DocumentRevision).where(
                DocumentRevision.document_id == first["document_id"]
            )
        ).all()
        assert all(revision.status == "inactive" for revision in revisions)
    no_access = s.client.post("/api/v1/query", headers=GROUP_GATE, json=query)
    assert no_access.status_code == 200, no_access.json()
    assert no_access.json()["data"]["citations"] == []
    assert PROBE not in no_access.text


@pytest.mark.parametrize("outcome", ["scope_revoked", "unavailable"])
def test_later_access_change_fences_an_index_with_an_older_proof(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    s = scenario
    original = s.commit(*s.ready("first"))
    s.publish()
    s.remote.revision = 2
    s.remote.text = "Second document version."
    pending = s.commit(*s.ready("newer"))
    publish = SqlAlchemyDocumentRepository.publish_index

    def interleave(
        repo: SqlAlchemyDocumentRepository,
        kb_id: str,
        index_id: str,
        revision_ids: tuple[str, ...],
        *,
        expected_active_index_version_id: str | None = None,
        require_current: bool = False,
        cloud_proofs: dict[str, tuple[int, str]] | None = None,
    ) -> None:
        assert cloud_proofs and pending["revision_id"] in cloud_proofs
        if outcome == "scope_revoked":
            assert s.bind(active=False) != s.binding_id
        else:
            with s.factory() as db, db.begin():
                db.execute(
                    update(CloudDocumentSource).values(
                        next_check_at=datetime.now(UTC) - timedelta(seconds=1)
                    )
                )
            s.remote.outcome = "unavailable"
            s.worker()
        publish(
            repo,
            kb_id,
            index_id,
            revision_ids,
            expected_active_index_version_id=expected_active_index_version_id,
            require_current=require_current,
            cloud_proofs=cloud_proofs,
        )

    monkeypatch.setattr(SqlAlchemyDocumentRepository, "publish_index", interleave)
    job_id = s.publish()
    with s.factory() as session:
        document = session.get(Document, original["document_id"])
        revision = session.get(DocumentRevision, pending["revision_id"])
        job = session.get(Job, job_id)
        assert document and revision
        if outcome == "scope_revoked":
            assert document.active_revision_id is None
            assert revision.status == "inactive"
        else:
            assert document.active_revision_id == original["revision_id"]
            assert revision.status == "ready"
        assert job and job.status == "failed"


def test_link_intake_waits_for_compatible_queue_consumers(scenario: Scenario) -> None:
    s = scenario
    with s.factory() as db, db.begin():
        touch_worker_heartbeat(db, worker_id="old-worker", meta={"lease_seconds": 60})
    assert s.capabilities() == []
    link = "https://share.example.test/wiki/wiki-node"
    assert s.queue("scope-ready", link, 503)["reason"] == "import_workers_unavailable"
    with s.factory() as db, db.begin():
        touch_worker_heartbeat(
            db,
            worker_id="old-worker",
            now=datetime.now(UTC) - timedelta(minutes=10),
        )
    assert s.capabilities() == [
        {"binding_id": s.binding_id, "link_types": ["docx", "wiki"]}
    ]
    assert s.queue("scope-ready", link)["job_id"]


def test_compatible_worker_schedules_access_rechecks_during_a_mixed_deploy(
    scenario: Scenario,
) -> None:
    s = scenario
    receipt = s.commit(*s.ready("periodic"))
    s.publish()
    with s.factory() as session, session.begin():
        touch_worker_heartbeat(session, worker_id="file-only-worker", meta={})
        source = session.get(CloudDocumentSource, receipt["document_id"])
        assert source is not None
        source.next_check_at = datetime.now(UTC) - timedelta(seconds=1)
    assert s.capabilities() == []
    s.remote.outcome = "denied"
    s.worker()
    with s.factory() as session:
        source = session.get(CloudDocumentSource, receipt["document_id"])
        assert source is not None and not source.allowed


def test_concurrent_cloud_confirmations_return_the_same_receipt(
    scenario: Scenario,
) -> None:
    s = scenario
    root, fingerprint = s.ready("concurrent")
    gate = Barrier(2)

    def synchronize_inspects() -> None:
        gate.wait(timeout=5)

    s.remote.before_inspect = synchronize_inspects
    with ThreadPoolExecutor(max_workers=2) as executor:
        requests = [executor.submit(s.commit, root, fingerprint) for _ in range(2)]
        first, second = [request.result(timeout=10) for request in requests]
    assert first == second
    assert s.commit(root, fingerprint) == first


def test_evaluation_import_rechecks_document_retirement_after_cloud_probe(
    scenario: Scenario,
) -> None:
    s = scenario
    source = s.commit(*s.ready("evaluation-source"))
    s.publish()
    route = "/api/v1/admin/evaluation/datasets"
    rows = (
        "case_id,user_input,reference,expected_document,evidence_anchor,expected_no_answer\n"
        f"Q1,What is the baseline marker?,{PROBE},Synthetic cloud document,{PROBE},否\n"
    ).encode()
    files = {"file": ("cases.csv", rows, "text/csv")}
    data = {"source_knowledge_base_id": "default"}
    first = s.client.post(
        route,
        data={**data, "name": "Cloud annotation evaluation"},
        files=files,
        headers=s.headers,
    )
    assert first.status_code == 201, first.json()
    versions = f"{route}/{first.json()['data']['id']}/versions"
    entered, retired = Event(), Event()

    def wait_for_retirement() -> None:
        entered.set()
        assert retired.wait(timeout=10)

    s.remote.before_inspect = wait_for_retirement
    with ThreadPoolExecutor(max_workers=1) as executor:
        upload = executor.submit(
            s.client.post, versions, data=data, files=files, headers=s.headers
        )
        try:
            assert entered.wait(timeout=5)
            response = s.client.post(
                f"/api/v1/admin/documents/{source['document_id']}/deactivate",
                headers=s.headers,
            )
            assert response.status_code == 200
        finally:
            retired.set()
        conflict = upload.result(timeout=10)
    assert conflict.status_code == 409, conflict.json()
    assert conflict.json()["data"]["reason"] == "source_changed"
    listed = s.client.get(versions, headers=s.headers)
    assert listed.status_code == 200, listed.json()
    assert [item["version_number"] for item in listed.json()["data"]["items"]] == [1]


def test_oversized_cloud_snapshot_is_rejected_before_expanding_chunks(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(binary, "MAX_PREVIEW_BYTES", 1024)
    scenario.remote.heading_path = ("重复的章节" * 110,)

    def unexpected_split(*_args: object) -> None:
        pytest.fail("an oversized source snapshot should not be split")

    monkeypatch.setattr(chunking, "_split_source_text", unexpected_split)
    queued = scenario.queue(
        "oversized-preview", "https://share.example.test/wiki/wiki-node"
    )
    scenario.worker()
    result = scenario.client.get(
        f"{IMPORTS}/{queued['import_id']}", headers=scenario.headers
    )
    assert result.status_code == 200
    status = result.json()["data"]
    assert (status["status"], status["failure_reason"]) == ("failed", "parse_limit")


def test_disabled_approval_stops_embedding_before_source_text_is_read(
    scenario: Scenario,
) -> None:
    s = scenario
    s.commit(*s.ready("first"))

    class RecordingProvider(FakeEmbeddingProvider):
        calls = 0

        def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
            self.calls += 1
            return super().embed_documents(texts)

    provider = RecordingProvider()
    with s.factory() as session:
        index = DefaultIndexingService.create(
            session,
            settings=replace(s.settings, cloud_docs=None),
            provider=provider,
        )
        with pytest.raises(StaleIndexSnapshotError, match="scope is unavailable"):
            index.build_index("default")
    assert provider.calls == 0


def test_a_new_reader_group_cannot_read_an_earlier_unapproved_revision(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = scenario.commit(*scenario.ready("original-reader-group"))
    scenario.publish()
    request = {"knowledge_base_id": "default", "question": PROBE}
    original_query = scenario.client.post(
        "/api/v1/query", headers=GROUP_GATE, json=request
    )
    assert original_query.status_code == 200
    assert original_query.json()["data"]["citations"]

    config = scenario.settings.cloud_docs
    assert config is not None
    approval = replace(config.approvals[0], reader_group_id="replacement-group")
    next_settings = replace(
        scenario.settings, cloud_docs=replace(config, approvals=(approval,))
    )
    new_reader_group = replace(
        scenario,
        settings=next_settings,
        client=cast(
            Client,
            TestClient(
                create_app(
                    settings=next_settings,
                    session_factory=scenario.factory,
                )
            ),
        ),
    )
    assert not JobWorker(
        scenario.factory, next_settings, "cloud-fixture-worker"
    ).run_once()
    assert (
        new_reader_group.client.post(
            "/api/v1/query",
            headers=GROUP_GATE,
            json=request,
        ).status_code
        == 403
    )

    new_reader_group.remote.text = (
        "The revised document contains revised-only-evidence."
    )
    new_reader_group.remote.revision = 2
    updated = new_reader_group.commit(
        *new_reader_group.ready("replacement-reader-group")
    )
    assert updated["document_id"] == old["document_id"]
    assert updated["revision_id"] != old["revision_id"]

    latest = new_reader_group.client.post(
        "/api/v1/query", headers=GROUP_GATE, json=request
    )
    assert latest.status_code == 200
    assert latest.json()["data"]["citations"] == []
    historical = new_reader_group.client.get(
        f"/api/v1/admin/revisions/{old['revision_id']}/chunks",
        headers=scenario.headers,
    )
    assert historical.status_code == 403
    assert (
        new_reader_group.client.get(
            f"/api/v1/admin/revisions/{updated['revision_id']}/chunks",
            headers=scenario.headers,
        ).status_code
        == 200
    )

    retrieve = PgHybridRetriever.retrieve

    def publish_before_retrieval(
        retriever: PgHybridRetriever, query: RetrievalRequest
    ) -> RetrievalResult:
        new_reader_group.publish()
        return retrieve(retriever, query)

    with monkeypatch.context() as patch:
        patch.setattr(PgHybridRetriever, "retrieve", publish_before_retrieval)
        old_scope = scenario.client.post(
            "/api/v1/query",
            headers=GROUP_GATE,
            json={**request, "question": "revised-only-evidence"},
        )
    assert old_scope.status_code == 403
    assert "revised-only-evidence" not in old_scope.text

    published = new_reader_group.client.post(
        "/api/v1/query",
        headers=GROUP_GATE,
        json={**request, "question": "revised-only-evidence"},
    )
    assert published.status_code == 200
    assert "revised-only-evidence" in published.text
    assert PROBE not in published.text


@pytest.mark.parametrize("path", ["wiki/wiki-node", "docx/object"])
def test_reimport_retires_a_published_document_observed_outside_the_scope(
    scenario: Scenario,
    path: str,
) -> None:
    receipt = scenario.commit(*scenario.ready("published-before-move"))
    scenario.publish()
    scenario.remote.outcome = "moved"
    reimport = scenario.queue(
        "outside-after-move", f"https://share.example.test/{path}"
    )
    scenario.worker()
    status = scenario.client.get(
        f"{IMPORTS}/{reimport['import_id']}", headers=scenario.headers
    )
    assert status.status_code == 200
    assert status.json()["data"]["failure_reason"] == "source_out_of_scope"

    protected = scenario.client.post(
        "/api/v1/query",
        headers=GROUP_GATE,
        json={"question": PROBE},
    )
    assert protected.status_code == 200
    assert protected.json()["data"]["citations"] == []
    history = scenario.client.get(
        f"/api/v1/admin/revisions/{receipt['revision_id']}/chunks",
        headers=scenario.headers,
    )
    assert history.status_code == 403


@pytest.mark.parametrize(
    "soft_delete", [False, True], ids=["deactivate", "soft-delete"]
)
def test_preview_created_before_retirement_cannot_reactivate_the_document(
    scenario: Scenario, soft_delete: bool
) -> None:
    s = scenario
    original = s.commit(*s.ready("original"))
    s.publish()
    s.remote.revision = 2
    s.remote.text = f"Updated synthetic document contains {PROBE}."
    pending = s.ready("preview-before-retirement")
    path = f"/api/v1/admin/documents/{original['document_id']}"
    if soft_delete:
        retired = s.client.delete(path, headers=s.headers)
    else:
        retired = s.client.post(f"{path}/deactivate", headers=s.headers)
    assert retired.status_code == 200
    assert s.commit(*pending, status=409)["reason"] == "source_changed"
    s.publish()
    query = {"question": PROBE, "top_k": 4}
    stopped = s.client.post("/api/v1/query", headers=GROUP_GATE, json=query)
    assert stopped.status_code == 200, stopped.json()
    assert stopped.json()["data"]["no_answer"] is True
    assert stopped.json()["data"]["citations"] == []

    # Fresh imports still require explicit confirmation and valid source access.
    fresh = s.commit(*s.ready("preview-after-retirement"))
    assert fresh["document_id"] == original["document_id"]
    assert fresh["revision_id"] != original["revision_id"]
    s.publish()
    after = s.client.post("/api/v1/query", headers=GROUP_GATE, json=query)
    assert after.status_code == 200, after.json()
    assert [
        citation["document_id"] for citation in after.json()["data"]["citations"]
    ] == [original["document_id"]]


def test_cloud_import_admission_ignores_evaluation_workers(scenario: Scenario) -> None:
    s = scenario
    with s.factory.begin() as session:
        touch_worker_heartbeat(
            session,
            worker_id="cloud-fixture-worker",
            now=datetime.now(UTC) - timedelta(minutes=2),
        )
    evaluator = JobWorker(
        s.factory, s.settings, "evaluation-cloud-fixture", role="evaluation"
    )
    assert not evaluator.run_once()
    assert s.capabilities() == []
    link = "https://share.example.test/wiki/wiki-node"
    assert (
        s.queue("no-ordinary-worker", link, status=503)["reason"]
        == "import_workers_unavailable"
    )
    assert not JobWorker(s.factory, s.settings, "cloud-fixture-worker").run_once()
    assert s.capabilities()
    assert s.queue("ordinary-worker-ready", link)["import_id"]


def test_cloud_sync_publishes_incrementally_and_revokes_a_confirmed_missing_doc(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = scenario
    settings = replace(s.settings, cloud_sync_enabled=True)
    client = cast(
        Client, TestClient(create_app(settings=settings, session_factory=s.factory))
    )
    worker = JobWorker(s.factory, settings, "cloud-fixture-worker")
    path = f"{KB}/cloud-sync-runs"
    body = {"client_request_id": "synthetic-sync-one"}
    assert client.post(path, json=body, headers=s.headers).status_code == 503
    assert not worker.run_once()

    def run(key: str) -> dict[str, Any]:
        payload = {"client_request_id": key}
        started = client.post(path, json=payload, headers=s.headers)
        assert started.status_code == 202, started.text
        receipt = started.json()["data"]
        assert (
            client.post(path, json=payload, headers=s.headers).json()["data"] == receipt
        )
        assert worker.run_once()
        status = client.get(path, headers=s.headers).json()["data"]["items"][0]
        assert status["status"] == "succeeded", (
            status,
            client.get(
                f"/api/v1/admin/jobs/{receipt['job_id']}", headers=s.headers
            ).text,
        )
        assert status["scan_complete"] is True
        return status

    assert run("first")["success_count"] == 1
    assert s.remote.reads == 1
    first_doc = client.get(f"{KB}/documents", headers=s.headers).json()["data"][
        "items"
    ][0]
    assert run("no-change")["skip_count"] == 2
    assert s.remote.reads == 1

    s.remote.revision += 1
    s.remote.text = "Published revision two answers a fresh question."
    assert run("changed")["success_count"] == 1
    updated = client.get(f"{KB}/documents", headers=s.headers).json()["data"]["items"][
        0
    ]
    assert updated["id"] == first_doc["id"]
    assert updated["active_revision_id"] != first_doc["active_revision_id"]

    generate = FakeAnswerGenerator.generate

    def lose_evidence_during_answer(
        generator: FakeAnswerGenerator,
        request: AnswerRequest,
    ) -> GeneratedAnswer:
        s.remote.outcome = "unavailable"
        return generate(generator, request)

    with monkeypatch.context() as during_generation:
        during_generation.setattr(
            FakeAnswerGenerator, "generate", lose_evidence_during_answer
        )
        response = client.post(
            "/api/v1/query",
            headers=GROUP_GATE,
            json={"question": "Published revision two"},
        )
        assert response.status_code == 503, response.text
        assert "citations" not in response.json()["data"]
        assert s.remote.outcome == "unavailable"
    s.remote.outcome = "allowed"

    s.remote.listing_unavailable = True
    listing_failure = client.post(
        path, json={"client_request_id": "partial-directory"}, headers=s.headers
    )
    assert listing_failure.status_code == 202, listing_failure.text
    assert worker.run_once()
    during = client.get(path, headers=s.headers).json()["data"]["items"][0]
    assert not during["scan_complete"] and during["status"] == "pending"
    with s.factory.begin() as session:
        source = session.get_one(CloudDocumentSource, updated["id"])
        assert source.allowed
        scheduled = session.get_one(Job, listing_failure.json()["data"]["job_id"])
        scheduled.run_after = datetime.now(UTC) - timedelta(seconds=1)
    s.remote.listing_unavailable = False
    assert worker.run_once()

    s.remote.outcome = "moved"
    assert run("retired")["success_count"] == 1
    response = client.post(
        "/api/v1/query", headers=GROUP_GATE, json={"question": PROBE}
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["no_answer"] is True


@pytest.mark.parametrize("old_claimed", [False, True])
def test_cloud_sync_releases_active_slot_after_approval_rotation(
    scenario: Scenario, old_claimed: bool
) -> None:
    from rag_anchor.jobs.queue import claim_job_by_id

    s = scenario
    settings = replace(s.settings, cloud_sync_enabled=True)
    old_cloud = settings.cloud_docs
    assert old_cloud is not None
    old = old_cloud.approvals[0]
    new_cloud = replace(old_cloud, approvals=(replace(old, reader_group_id="rotated"),))
    new_settings = replace(settings, cloud_docs=new_cloud)
    path = f"{KB}/cloud-sync-runs"
    endpoint = f"{KB}/cloud-sync-schedule"
    client = cast(
        Client, TestClient(create_app(settings=settings, session_factory=s.factory))
    )
    worker = JobWorker(s.factory, settings, "cloud-fixture-worker")
    assert not worker.run_once()
    old_receipt = client.post(
        path, json={"client_request_id": "old-scope"}, headers=s.headers
    ).json()["data"]
    if old_claimed:
        with s.factory.begin() as session:
            assert (
                claim_job_by_id(
                    session,
                    old_receipt["job_id"],
                    worker_id="cloud-fixture-worker",
                    lease_seconds=120,
                )
                is not None
            )

    new_worker = JobWorker(s.factory, new_settings, "cloud-fixture-worker")
    rotated = cast(
        Client, TestClient(create_app(settings=new_settings, session_factory=s.factory))
    )
    initial = rotated.get(endpoint, headers=s.headers)
    assert initial.is_success, initial.text
    assert initial.json()["data"]["active_job_id"] is None
    updated = rotated.put(
        endpoint,
        headers=s.headers,
        json={
            "enabled": True,
            "interval_minutes": 60,
            "expected_version": initial.json()["data"]["version"],
        },
    )
    assert updated.is_success, updated.text
    assert not new_worker.run_once()
    new_run = rotated.post(
        path, json={"client_request_id": "new-scope"}, headers=s.headers
    )
    assert new_run.status_code == 202, new_run.text
    new_receipt = new_run.json()["data"]
    assert new_receipt["job_id"] != old_receipt["job_id"]
    with s.factory() as session:
        assert session.get_one(Job, old_receipt["job_id"]).status == "cancelled"
    assert new_worker.run_once()
    runs = rotated.get(path, headers=s.headers).json()["data"]["items"]
    assert [(run["job_id"], run["status"]) for run in runs] == [
        (new_receipt["job_id"], "succeeded")
    ]


@pytest.mark.parametrize("cursor_expired", [False, True])
def test_cloud_sync_directory_retries_from_the_right_page(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, cursor_expired: bool
) -> None:
    s = scenario
    settings = replace(s.settings, cloud_sync_enabled=True)
    worker = JobWorker(s.factory, settings, "cloud-fixture-worker")
    client = cast(
        Client, TestClient(create_app(settings=settings, session_factory=s.factory))
    )
    assert not worker.run_once()
    calls: list[str | None] = []

    def children(parent: str | None, cursor: str | None) -> WikiPage:
        calls.append(cursor)
        if len(calls) == 2:
            if cursor_expired:
                from rag_anchor.sources.cloud_docs import WikiCursorRejected

                raise WikiCursorRejected()
            raise CloudSourceError("source_unavailable")
        if cursor is None:
            return WikiPage(Remote().wiki_children(parent, None).items, "cursor")
        assert cursor == "cursor"
        return WikiPage((), None)

    monkeypatch.setattr(s.remote, "wiki_children", children)
    path = f"{KB}/cloud-sync-runs"
    created = client.post(
        path, json={"client_request_id": "page-retry"}, headers=s.headers
    )
    assert created.status_code == 202, created.text
    assert worker.run_once()
    with s.factory.begin() as session:
        job = session.get_one(Job, created.json()["data"]["job_id"])
        assert job.status == "pending"
        job.run_after = datetime.now(UTC)
    assert worker.run_once()
    expected = (
        [None, "cursor", None, "cursor"]
        if cursor_expired
        else [None, "cursor", "cursor"]
    )
    assert calls == expected
    result = client.get(path, headers=s.headers).json()["data"]["items"][0]
    assert result["status"] == "succeeded"
    assert result["success_count"] == 1


def test_cloud_sync_retained_source_rate_limit_defers_retry_and_publish(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = scenario
    settings = replace(s.settings, cloud_sync_enabled=True)
    worker = JobWorker(s.factory, settings, "cloud-fixture-worker")
    client = cast(
        Client, TestClient(create_app(settings=settings, session_factory=s.factory))
    )
    path = f"{KB}/cloud-sync-runs"
    assert not worker.run_once()
    first = client.post(path, json={"client_request_id": "first"}, headers=s.headers)
    assert first.status_code == 202, first.text
    assert worker.run_once()
    assert (
        client.get(path, headers=s.headers).json()["data"]["items"][0]["status"]
        == "succeeded"
    )

    retry_after = datetime.now(UTC) + timedelta(minutes=5)
    permitted = s.remote.inspect
    old_children = s.remote.wiki_children

    def inspect(target: CloudTarget) -> tuple[int, str]:
        if target.object_id == "new-object":
            return 1, "New synthetic document"
        raise CloudSourceError("source_unavailable", retry_after=retry_after)

    def children(parent: str | None, cursor: str | None) -> WikiPage:
        prior = old_children(parent, cursor)
        new = WikiNode("123", "new-node", "new-object", "docx", "origin", "root", False)
        return WikiPage((new, *prior.items), None)

    monkeypatch.setattr(s.remote, "inspect", inspect)
    monkeypatch.setattr(s.remote, "wiki_children", children)
    second = client.post(path, json={"client_request_id": "second"}, headers=s.headers)
    assert second.status_code == 202, second.text
    assert worker.run_once()
    second_job = second.json()["data"]["job_id"]
    with s.factory() as session:
        job = session.get_one(Job, second_job)
        assert job.status == "pending"
        assert job.run_after == retry_after
        active = session.scalars(select(Document.active_revision_id)).all()
        assert sum(rev is not None for rev in active) == 1
    schedule = client.get(f"{KB}/cloud-sync-schedule", headers=s.headers).json()["data"]
    assert datetime.fromisoformat(schedule["blocked_until"]) == retry_after
    assert not worker.run_once()

    def restored_inspect(target: CloudTarget) -> tuple[int, str]:
        if target.object_id == "new-object":
            return 1, "New synthetic document"
        return permitted(target)

    monkeypatch.setattr(s.remote, "inspect", restored_inspect)
    with s.factory.begin() as session:
        session.get_one(Job, second_job).run_after = datetime.now(UTC)
    assert worker.run_once()
    assert (
        client.get(path, headers=s.headers).json()["data"]["items"][0]["status"]
        == "succeeded"
    )
