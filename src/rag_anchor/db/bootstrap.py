"""Idempotent database bootstrap helpers."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_anchor.config import Settings, get_settings
from rag_anchor.db.models import KnowledgeBase


def ensure_default_knowledge_base(
    session: Session,
    settings: Settings | None = None,
) -> KnowledgeBase:
    """Create the configured default knowledge base if it is missing."""

    resolved = settings or get_settings()
    knowledge_base_id = resolved.default_knowledge_base_id
    existing = session.get(KnowledgeBase, knowledge_base_id)
    if existing is not None:
        return existing

    by_name = session.scalar(
        select(KnowledgeBase).where(KnowledgeBase.name == knowledge_base_id)
    )
    if by_name is not None:
        return by_name

    knowledge_base = KnowledgeBase(
        id=knowledge_base_id,
        name=knowledge_base_id,
        status="active",
        active_index_version_id=None,
    )
    session.add(knowledge_base)
    session.flush()
    return knowledge_base
