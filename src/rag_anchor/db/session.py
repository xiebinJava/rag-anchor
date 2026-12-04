"""SQLAlchemy engine and session helpers."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager

from sqlalchemy import Engine
from sqlalchemy import create_engine as sa_create_engine
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.config import Settings, get_settings


def create_engine(settings: Settings | None = None) -> Engine:
    """Create a SQLAlchemy engine for the configured database URL."""

    resolved = settings or get_settings()
    return sa_create_engine(resolved.database_url, pool_pre_ping=True)


def create_session_factory(
    engine: Engine | None = None,
    settings: Settings | None = None,
) -> sessionmaker[Session]:
    """Create a session factory bound to the given or default engine."""

    bound_engine = engine or create_engine(settings)
    return sessionmaker(bind=bound_engine, expire_on_commit=False, autoflush=False)


@contextmanager
def session_scope(
    session_factory: sessionmaker[Session],
) -> Generator[Session, None, None]:
    """Yield a session and commit on success, rollback on error."""

    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
