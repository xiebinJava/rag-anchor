"""Unit and integration-style tests for PreviewService ownership and lifecycle."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.config import Settings
from rag_anchor.db.models import Admin
from rag_anchor.documents.chunk_config import ChunkConfig
from rag_anchor.documents.parsers import content_hash as hash_text
from rag_anchor.uploads.service import (
    PreviewConflictError,
    PreviewNotFoundError,
    PreviewService,
    PreviewValidationError,
)

pytestmark = pytest.mark.integration


def _ensure_admin(session: Session, admin_id: str = "admin-1") -> str:
    existing = session.get(Admin, admin_id)
    if existing is None:
        session.add(
            Admin(
                id=admin_id,
                username=f"user-{admin_id}",
                password_hash="not-a-real-hash",
            )
        )
        session.flush()
    return admin_id


def _service(session: Session, settings: Settings | None = None) -> PreviewService:
    return PreviewService(
        session,
        settings=settings
        or Settings(
            database_url="postgresql+psycopg://unused",
            preview_max_bytes=10 * 1024 * 1024,
            preview_ttl_seconds=3600,
        ),
    )


def test_preview_readable_only_by_owning_admin(
    db_session: Session, migrated_database: Settings
) -> None:
    kb = migrated_database.default_knowledge_base_id
    owner = _ensure_admin(db_session, "owner-a")
    other = _ensure_admin(db_session, "owner-b")
    service = _service(db_session)
    config = ChunkConfig()
    preview = service.create(
        admin_id=owner,
        knowledge_base_id=kb,
        filename="note.md",
        content=b"# Hello\n\nbody\n",
        media_type="text/markdown",
        config=config,
    )
    db_session.commit()

    owned = service.get_owned(preview.id, admin_id=owner)
    assert owned.id == preview.id
    assert owned.admin_id == owner
    assert owned.knowledge_base_id == kb
    assert owned.filename == "note.md"
    assert owned.config_hash == config.stable_hash()
    assert owned.status == "pending"

    with pytest.raises(PreviewNotFoundError):
        service.get_owned(preview.id, admin_id=other)


def test_expired_or_consumed_preview_cannot_be_consumed_again(
    db_session: Session, migrated_database: Settings
) -> None:
    kb = migrated_database.default_knowledge_base_id
    admin_id = _ensure_admin(db_session)
    service = _service(db_session)
    config = ChunkConfig()
    content = b"# Title\n\ncontent line\n"
    preview = service.create(
        admin_id=admin_id,
        knowledge_base_id=kb,
        filename="doc.md",
        content=content,
        media_type="text/markdown",
        config=config,
    )
    db_session.flush()

    source = service.consume(
        preview.id,
        admin_id=admin_id,
        expected_content_hash=preview.content_hash,
        expected_config_hash=preview.config_hash,
    )
    assert source.external_id
    assert source.content == content.decode("utf-8")
    assert source.content_hash == hash_text(source.content)
    assert source.metadata.get("filename") == "doc.md"
    db_session.flush()

    with pytest.raises(PreviewConflictError):
        service.consume(
            preview.id,
            admin_id=admin_id,
            expected_content_hash=preview.content_hash,
            expected_config_hash=preview.config_hash,
        )

    expired = service.create(
        admin_id=admin_id,
        knowledge_base_id=kb,
        filename="old.txt",
        content=b"stale body\n",
        media_type="text/plain",
        config=config,
    )
    # Force expiry in the past.
    from rag_anchor.db.models import DocumentPreview

    row = db_session.get(DocumentPreview, expired.id)
    assert row is not None
    row.expires_at = datetime.now(UTC) - timedelta(minutes=5)
    db_session.flush()

    with pytest.raises(PreviewConflictError):
        service.consume(
            expired.id,
            admin_id=admin_id,
            expected_content_hash=expired.content_hash,
            expected_config_hash=expired.config_hash,
        )


def test_parser_input_preserves_crlf_spaces_and_unicode(
    db_session: Session, migrated_database: Settings
) -> None:
    kb = migrated_database.default_knowledge_base_id
    admin_id = _ensure_admin(db_session)
    service = _service(db_session)
    raw = "  leading\r\n中间 unicode\r\ntrailing  \r\n".encode()
    preview = service.create(
        admin_id=admin_id,
        knowledge_base_id=kb,
        filename="exact.txt",
        content=raw,
        media_type="text/plain",
        config=ChunkConfig(),
    )
    source = service.consume(
        preview.id,
        admin_id=admin_id,
        expected_content_hash=preview.content_hash,
        expected_config_hash=preview.config_hash,
    )
    assert source.content == "  leading\r\n中间 unicode\r\ntrailing  \r\n"
    assert source.content.encode("utf-8") == raw


def test_rejects_unsupported_empty_and_oversized(
    db_session: Session, migrated_database: Settings
) -> None:
    kb = migrated_database.default_knowledge_base_id
    admin_id = _ensure_admin(db_session)
    settings = Settings(
        database_url=migrated_database.database_url,
        preview_max_bytes=32,
        preview_ttl_seconds=60,
    )
    service = _service(db_session, settings)
    config = ChunkConfig()

    with pytest.raises(PreviewValidationError):
        service.create(
            admin_id=admin_id,
            knowledge_base_id=kb,
            filename="photo.pdf",
            content=b"%PDF-1.4",
            media_type="application/pdf",
            config=config,
        )
    with pytest.raises(PreviewValidationError):
        service.create(
            admin_id=admin_id,
            knowledge_base_id=kb,
            filename="empty.md",
            content=b"",
            media_type="text/markdown",
            config=config,
        )
    with pytest.raises(PreviewValidationError):
        service.create(
            admin_id=admin_id,
            knowledge_base_id=kb,
            filename="big.md",
            content=b"x" * 33,
            media_type="text/markdown",
            config=config,
        )


def test_update_config_and_hash_mismatch(
    db_session: Session, migrated_database: Settings
) -> None:
    kb = migrated_database.default_knowledge_base_id
    admin_id = _ensure_admin(db_session)
    service = _service(db_session)
    original = ChunkConfig()
    preview = service.create(
        admin_id=admin_id,
        knowledge_base_id=kb,
        filename="tune.md",
        content=b"# Tune\n\nbody\n",
        media_type="text/markdown",
        config=original,
    )
    updated = service.update_config(
        preview.id,
        admin_id=admin_id,
        config=ChunkConfig(target_tokens=256, overlap_tokens=32, max_tokens=400),
    )
    assert updated.config_hash != original.stable_hash()
    assert updated.config.target_tokens == 256

    with pytest.raises(PreviewConflictError):
        service.consume(
            preview.id,
            admin_id=admin_id,
            expected_content_hash=preview.content_hash,
            expected_config_hash=original.stable_hash(),
        )


def test_consume_rejects_cached_config_after_another_session_updates_preview(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    from rag_anchor.db.models import DocumentPreview

    owner = _ensure_admin(db_session)
    service = _service(db_session)
    original = service.create(
        admin_id=owner,
        knowledge_base_id=migrated_database.default_knowledge_base_id,
        filename="tuned.txt",
        content=b"Synthetic preview fixture.",
        media_type="text/plain",
        config=ChunkConfig(),
    )
    db_session.commit()
    cached = db_session.get(DocumentPreview, original.id)
    assert cached is not None

    with session_factory() as other_session:
        updated = _service(other_session).update_config(
            original.id,
            admin_id=owner,
            config=ChunkConfig(target_tokens=128, overlap_tokens=16),
        )
        other_session.commit()

    assert cached.chunk_config_hash == original.config_hash
    assert updated.config_hash != original.config_hash
    with pytest.raises(PreviewConflictError, match="preview config hash mismatch"):
        service.consume(
            original.id,
            admin_id=owner,
            expected_content_hash=original.content_hash,
            expected_config_hash=original.config_hash,
        )


def test_delete_expired_removes_rows(
    db_session: Session, migrated_database: Settings
) -> None:
    kb = migrated_database.default_knowledge_base_id
    admin_id = _ensure_admin(db_session)
    service = _service(db_session)
    preview = service.create(
        admin_id=admin_id,
        knowledge_base_id=kb,
        filename="soon.txt",
        content=b"bye\n",
        media_type="text/plain",
        config=ChunkConfig(),
    )
    from rag_anchor.db.models import DocumentPreview

    row = db_session.get(DocumentPreview, preview.id)
    assert row is not None
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db_session.flush()
    deleted = service.delete_expired(now=datetime.now(UTC))
    assert deleted >= 1
    assert db_session.get(DocumentPreview, preview.id) is None


def test_concurrent_consume_only_one_succeeds(
    db_session: Session,
    session_factory: sessionmaker[Session],
    migrated_database: Settings,
) -> None:
    """Two concurrent consume() calls: exactly one wins; the other conflicts.

    Regression for the pending-check-then-update race that could create two
    Document/Revision pairs from a single preview.
    """

    kb = migrated_database.default_knowledge_base_id
    admin_id = _ensure_admin(db_session)
    service = _service(db_session)
    config = ChunkConfig()
    content = b"# Concurrent\n\nbody\n"
    preview = service.create(
        admin_id=admin_id,
        knowledge_base_id=kb,
        filename="race.md",
        content=content,
        media_type="text/markdown",
        config=config,
    )
    db_session.commit()

    barrier = threading.Barrier(2)
    results: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        session = session_factory()
        try:
            svc = _service(session)
            barrier.wait(timeout=5.0)
            # Hold briefly after both are ready so both enter consume around
            # the same time; FOR UPDATE serializes the row lock.
            time.sleep(0.05)
            svc.consume(
                preview.id,
                admin_id=admin_id,
                expected_content_hash=preview.content_hash,
                expected_config_hash=preview.config_hash,
            )
            session.commit()
            with lock:
                results.append("ok")
        except PreviewConflictError:
            session.rollback()
            with lock:
                results.append("conflict")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
            try:
                barrier.abort()
            except Exception:  # noqa: BLE001
                pass
            session.rollback()
        finally:
            session.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
    assert all(not t.is_alive() for t in threads)
    assert errors == [], errors
    assert sorted(results) == ["conflict", "ok"]

    from rag_anchor.db.models import DocumentPreview

    row = db_session.get(DocumentPreview, preview.id)
    db_session.refresh(row)
    assert row is not None
    assert row.status == "consumed"
