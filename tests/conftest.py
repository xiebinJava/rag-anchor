"""Fixtures for PostgreSQL-backed integration tests."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.config import Settings, get_settings
from rag_anchor.db.bootstrap import ensure_default_knowledge_base
from rag_anchor.db.session import create_engine, create_session_factory

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_TABLES = (
    "document_previews",
    "document_source_contents",
    "knowledge_base_chunk_configs",
    "sync_runs",
    "worker_heartbeats",
    "jobs",
    "knowledge_source_bindings",
    "admin_tokens",
    "admins",
    "knowledge_bases",
    "documents",
    "document_retirements",
    "document_revisions",
    "chunks",
    "chunk_embeddings",
    "index_versions",
)


def _database_url() -> str:
    return os.environ.get(
        "RAG_ANCHOR_DATABASE_URL",
        get_settings().database_url,
    )


def _wait_for_database(engine: Engine, timeout_seconds: float = 60.0) -> None:
    deadline = time.time() + timeout_seconds
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            return
        except Exception as exc:  # noqa: BLE001 - retry until ready
            last_error = exc
            time.sleep(1.0)
    raise RuntimeError(f"database not ready: {last_error}")


def _run_alembic(database_url: str, *args: str) -> None:
    env = os.environ.copy()
    env["RAG_ANCHOR_DATABASE_URL"] = database_url
    subprocess.run(
        ["uv", "run", "alembic", *args],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture(scope="session")
def settings() -> Settings:
    return Settings(
        database_url=_database_url(),
        default_knowledge_base_id=os.environ.get(
            "RAG_ANCHOR_DEFAULT_KNOWLEDGE_BASE_ID", "default"
        ),
    )


@pytest.fixture(scope="session")
def engine(settings: Settings) -> Iterator[Engine]:
    engine = create_engine(settings)
    try:
        _wait_for_database(engine)
    except RuntimeError as exc:
        pytest.skip(f"PostgreSQL unavailable for integration tests: {exc}")
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def migrated_database(engine: Engine, settings: Settings) -> Settings:
    _run_alembic(settings.database_url, "upgrade", "head")
    with engine.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    return settings


@pytest.fixture
def db_session(engine: Engine, migrated_database: Settings) -> Iterator[Session]:
    factory = create_session_factory(engine=engine, settings=migrated_database)
    with engine.begin() as connection:
        for table in reversed(REQUIRED_TABLES):
            connection.execute(text(f"TRUNCATE TABLE {table} CASCADE"))

    session = factory()
    try:
        ensure_default_knowledge_base(session, migrated_database)
        session.commit()
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@pytest.fixture
def session_factory(
    engine: Engine, migrated_database: Settings
) -> sessionmaker[Session]:
    return create_session_factory(engine=engine, settings=migrated_database)
