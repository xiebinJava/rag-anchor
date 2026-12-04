"""Job kind/status constants shared by API and executor."""

from __future__ import annotations

from typing import Literal

JobKind = Literal[
    "reindex_knowledge_base",
    "reindex_document",
    "sync_knowledge_base",
]
JobStatus = Literal["pending", "running", "succeeded", "failed", "cancelled"]

KIND_REINDEX_KB = "reindex_knowledge_base"
KIND_REINDEX_DOCUMENT = "reindex_document"
KIND_SYNC_KB = "sync_knowledge_base"

JOB_KINDS: frozenset[str] = frozenset(
    {
        KIND_REINDEX_KB,
        KIND_REINDEX_DOCUMENT,
        KIND_SYNC_KB,
    }
)
JOB_STATUSES: frozenset[str] = frozenset(
    {"pending", "running", "succeeded", "failed", "cancelled"}
)
