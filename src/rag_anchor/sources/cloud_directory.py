"""Bounded enumeration of an approved Feishu Wiki directory."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

from rag_anchor.sources.cloud_docs import CloudSourceError, CloudTarget
from rag_anchor.sources.cloud_docs_config import CloudApproval, valid_identifier

MAX_NODES = 500
MAX_DEPTH = 20
MAX_PAGES = 700


@dataclass(frozen=True, slots=True)
class WikiNode:
    space_id: str
    node_id: str
    object_id: str
    object_type: str
    node_type: str
    parent_id: str | None
    has_child: bool


@dataclass(frozen=True, slots=True)
class WikiPage:
    items: tuple[WikiNode, ...]
    next_cursor: str | None


@runtime_checkable
class WikiDirectory(Protocol):
    def wiki_root(self) -> WikiNode | None: ...
    def wiki_children(self, parent: str | None, cursor: str | None) -> WikiPage: ...


class PendingPage(BaseModel):
    parent: str | None
    depth: int = Field(ge=1, le=MAX_DEPTH)
    cursor: str | None = None
    visited_cursors: list[str] = Field(default_factory=list[str], max_length=MAX_PAGES)


class DirectoryScan(BaseModel):
    seen: list[str] = Field(default_factory=list[str], max_length=MAX_NODES)
    targets: dict[str, CloudTarget] = Field(
        default_factory=dict[str, CloudTarget], max_length=MAX_NODES
    )
    pending: list[PendingPage] = Field(
        default_factory=list[PendingPage], max_length=MAX_NODES
    )
    skipped: int = Field(default=0, ge=0, le=MAX_NODES)
    pages: int = Field(default=0, ge=0, le=MAX_PAGES)


def _record(state: DirectoryScan, approval: CloudApproval, node: WikiNode) -> bool:
    if (
        not valid_identifier(node.node_id)
        or node.node_id in state.seen
        or len(state.seen) >= MAX_NODES
    ):
        raise CloudSourceError("source_unavailable")
    state.seen.append(node.node_id)
    if node.node_type != "origin" or node.space_id != approval.space_id:
        state.skipped += 1
        return False
    if node.object_type != "docx":
        state.skipped += 1
        return node.has_child
    if not valid_identifier(node.object_id) or node.object_id in state.targets:
        raise CloudSourceError("source_unavailable")
    state.targets[node.object_id] = CloudTarget(
        node_id=node.node_id,
        object_id=node.object_id,
        url=f"https://{approval.share_host}/wiki/{node.node_id}",
    )
    return node.has_child


def scan_directory(
    client: WikiDirectory,
    approval: CloudApproval,
    *,
    resume: DirectoryScan | None = None,
    checkpoint: Callable[[DirectoryScan], None] | None = None,
) -> DirectoryScan:
    root = client.wiki_root()
    if (root.node_id if root is not None else None) != approval.root_node_id:
        raise CloudSourceError("source_unavailable")
    if root is not None and (
        root.node_type != "origin" or root.space_id != approval.space_id
    ):
        raise CloudSourceError("source_access_revoked")
    if resume is not None:
        state = resume.model_copy(deep=True)
    else:
        state = DirectoryScan()
        if root is None or _record(state, approval, root):
            state.pending.append(PendingPage(parent=approval.root_node_id, depth=1))

    while state.pending:
        if state.pages >= MAX_PAGES:
            raise CloudSourceError("source_unavailable")
        pending = state.pending[0]
        page = client.wiki_children(pending.parent, pending.cursor)
        state.pages += 1
        for child in page.items:
            if (child.parent_id or None) != pending.parent:
                raise CloudSourceError("source_unavailable")
            if _record(state, approval, child):
                if pending.depth == MAX_DEPTH:
                    raise CloudSourceError("source_unavailable")
                state.pending.append(
                    PendingPage(parent=child.node_id, depth=pending.depth + 1)
                )
        cursor = page.next_cursor
        if cursor is not None:
            if not 1 <= len(cursor) <= 2048 or cursor in pending.visited_cursors:
                raise CloudSourceError("source_unavailable")
            pending.visited_cursors.append(cursor)
            pending.cursor = cursor
        else:
            state.pending.pop(0)
        if checkpoint is not None:
            checkpoint(state)
    return state
