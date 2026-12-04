"""Read-only, optional adapter for a Wiki-backed cloud document service."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol, Self, cast
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from rag_anchor.documents.models import DocumentSection
from rag_anchor.sources.cloud_docs_config import (
    CloudApproval,
    CloudDocsSettings,
    valid_identifier,
)

CloudFailure = Literal[
    "source_out_of_scope",
    "source_access_revoked",
    "source_unavailable",
    "source_changed",
    "parse_limit",
]
CLOUD_SOURCE_TYPE = "cloud_docs"
_MAX_BYTES = 8 * 1024 * 1024
_MAX_PAGES = 100
_MAX_PARENT_DEPTH = 48
_MAX_REQUEST_SECONDS = 5.0
_REQUEST_PREFIX = "/open-apis"
_TEXT_KEYS = (
    "text",
    "bullet",
    "ordered",
    "code",
    "quote",
    "todo",
    *(f"heading{level}" for level in range(1, 10)),
)


if TYPE_CHECKING:
    from rag_anchor.sources.cloud_directory import WikiNode, WikiPage


class CloudSourceError(Exception):
    """Expose a stable reason without remote request or response data."""

    def __init__(
        self,
        reason: CloudFailure,
        *,
        target: CloudTarget | None = None,
        retry_after: datetime | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after
        self.target = target


def _retry_after(raw: str | None) -> datetime | None:
    if raw is None or len(raw) > 128:
        return None
    now = datetime.now(UTC)
    try:
        if raw.isascii() and raw.isdecimal():
            return now + timedelta(seconds=int(raw))
        parsed = parsedate_to_datetime(raw)
        return max(now, parsed.astimezone(UTC)) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


class WikiCursorRejected(CloudSourceError):
    """A previously issued Wiki directory cursor is no longer usable."""

    def __init__(self) -> None:
        super().__init__("source_unavailable")


class _RemoteUnavailable(CloudSourceError):
    def __init__(self, status: int, code: object, message: object) -> None:
        super().__init__("source_unavailable")
        self.wiki_cursor_rejected = (
            status in {200, 400}
            and code == 131002
            and isinstance(message, str)
            and message.strip().lower()
            in {
                "invalid page_token",
                "page_token expired",
                "page_token is expired",
                "page token expired",
            }
        )
        self.node_missing = (
            code == 131005 and message in ("node not found", "document not found")
        ) or (code == 131006 and message == "node permission denied")
        self.document_missing = (
            (status, code)
            in {
                (404, 1770002),
                (400, 1770003),
                (403, 1770032),
            }
            if type(code) is int
            else False
        )


class CloudTarget(BaseModel):
    model_config = ConfigDict(frozen=True)
    node_id: str
    object_id: str
    url: str


@dataclass(frozen=True, slots=True)
class CloudSnapshot:
    revision: int
    title: str
    sections: tuple[DocumentSection, ...]
    warnings: tuple[str, ...]


class CloudDocsAdapter(Protocol):
    def resolve(self, url: str) -> CloudTarget: ...
    def inspect(self, target: CloudTarget) -> tuple[int, str]: ...
    def read(self, target: CloudTarget) -> CloudSnapshot: ...


class CloudDocsFactory(Protocol):
    def __call__(
        self,
        config: CloudDocsSettings,
        approval: CloudApproval,
        *,
        checkpoint: Callable[[], None] | None = None,
        total_seconds: float = 60,
    ) -> AbstractContextManager[CloudDocsAdapter]: ...


class _Node(BaseModel):
    space_id: str
    node_token: str
    obj_token: str
    obj_type: str
    node_type: Literal["origin", "shortcut"]
    parent_node_token: str | None = None
    origin_space_id: str | None = None
    origin_node_token: str | None = None
    has_child: bool | None = None


class _Block(BaseModel):
    block_id: str
    parent_id: str | None = None
    children: list[str] = Field(default_factory=list)


def _record(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise CloudSourceError("source_unavailable")
    return cast(dict[str, Any], value)


def _items(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise CloudSourceError("source_unavailable")
    return cast(list[Any], value)


class CloudDocsClient:
    """Resolve approved links and return only verified document data."""

    def __init__(
        self,
        config: CloudDocsSettings,
        approval: CloudApproval,
        *,
        transport: httpx.BaseTransport | None = None,
        checkpoint: Callable[[], None] | None = None,
        total_seconds: float = 60,
    ) -> None:
        self.config = config
        self.approval = approval
        # The raw transport avoids request logging of path and query tokens.
        self._transport = transport or httpx.HTTPTransport(trust_env=False, retries=0)
        self._deadline = time.monotonic() + total_seconds
        self._checkpoint = checkpoint
        self._token: str | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self._transport.close()

    def _remaining(self) -> float:
        if self._checkpoint is not None:
            self._checkpoint()
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise CloudSourceError("source_unavailable")
        return min(_MAX_REQUEST_SECONDS, remaining)

    def _request(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        headers = {"accept": "application/json", "accept-encoding": "identity"}
        if json_body is None:
            if self._token is None:
                data = self._request(
                    "/auth/v3/tenant_access_token/internal",
                    json_body={
                        "app_id": self.config.app_id,
                        "app_secret": self.config.app_secret,
                    },
                )
                token = data.get("tenant_access_token")
                if (
                    not isinstance(token, str)
                    or not token.isascii()
                    or not token.isprintable()
                    or not token
                ):
                    raise CloudSourceError("source_unavailable")
                self._token = token
            headers["authorization"] = f"Bearer {self._token}"
        timeout = self._remaining()
        request = httpx.Request(
            "POST" if json_body is not None else "GET",
            self.config.api_origin + _REQUEST_PREFIX + path,
            headers=headers,
            params=params,
            json=json_body,
            extensions={
                "timeout": dict.fromkeys(("connect", "read", "write", "pool"), timeout)
            },
        )
        try:
            response = self._transport.handle_request(request)
            try:
                response.request = request
                status = response.status_code
                if status == 429:
                    raise CloudSourceError(
                        "source_unavailable",
                        retry_after=_retry_after(response.headers.get("Retry-After")),
                    )

                if (
                    response.is_redirect
                    or response.headers.get("content-encoding", "identity")
                    != "identity"
                ):
                    raise CloudSourceError("source_unavailable")
                body = bytearray()
                for part in response.iter_bytes():
                    if time.monotonic() >= self._deadline:
                        raise CloudSourceError("source_unavailable")
                    if len(body) + len(part) > _MAX_BYTES:
                        raise CloudSourceError("parse_limit")
                    body.extend(part)
                payload = _record(json.loads(body))
            finally:
                response.close()
        except (httpx.HTTPError, ValueError, RecursionError):
            raise CloudSourceError("source_unavailable") from None
        code = payload.get("code")
        if not 200 <= status < 300 or type(code) is not int or code != 0:
            raise _RemoteUnavailable(status, code, payload.get("msg"))
        return payload if json_body is not None else _record(payload.get("data"))

    def _node(self, token: str, *, by_object: bool = False) -> _Node:
        if not valid_identifier(token):
            raise CloudSourceError("source_unavailable")
        params = {"token": token}
        if by_object:
            params["obj_type"] = "docx"
        payload = self._request("/wiki/v2/spaces/get_node", params=params)
        node = self._parse_node(payload.get("node"))
        returned = node.obj_token if by_object else node.node_token
        if returned != token or not valid_identifier(node.node_token):
            raise CloudSourceError("source_unavailable")
        return node

    @staticmethod
    def _parse_node(raw: object) -> _Node:
        supported = dict(_record(raw))
        for key in ("space_id", "origin_space_id"):
            if type(supported.get(key)) is int:
                supported[key] = str(supported[key])
        try:
            return _Node.model_validate(supported)
        except ValidationError:
            raise CloudSourceError("source_unavailable") from None

    @staticmethod
    def _directory_node(node: _Node) -> WikiNode:
        from rag_anchor.sources.cloud_directory import WikiNode

        if node.has_child is None:
            raise CloudSourceError("source_unavailable")
        return WikiNode(
            node.space_id,
            node.node_token,
            node.obj_token,
            node.obj_type,
            node.node_type,
            node.parent_node_token,
            node.has_child,
        )

    def wiki_root(self) -> WikiNode | None:
        if self.approval.root_node_id is not None:
            return self._directory_node(self._node(self.approval.root_node_id))
        self._scope_is_readable()
        return None

    def wiki_children(self, parent: str | None, cursor: str | None) -> WikiPage:
        from rag_anchor.sources.cloud_directory import WikiPage

        params = {"page_size": "50"}
        if parent is not None:
            if not valid_identifier(parent):
                raise CloudSourceError("source_unavailable")
            params["parent_node_token"] = parent
        if cursor is not None:
            params["page_token"] = cursor
        try:
            data = self._request(
                f"/wiki/v2/spaces/{self.approval.space_id}/nodes", params=params
            )
        except _RemoteUnavailable as exc:
            if cursor is not None and exc.wiki_cursor_rejected:
                raise WikiCursorRejected() from None
            raise
        more, next_page = data.get("has_more"), data.get("page_token")
        if type(more) is not bool or (
            more and (not isinstance(next_page, str) or not next_page)
        ):
            raise CloudSourceError("source_unavailable")
        return WikiPage(
            tuple(
                self._directory_node(self._parse_node(raw))
                for raw in _items(data.get("items"))
            ),
            next_page if more and isinstance(next_page, str) else None,
        )

    def _in_scope(self, node: _Node) -> bool:
        if node.space_id != self.approval.space_id:
            return False
        seen: set[str] = set()
        for _ in range(_MAX_PARENT_DEPTH):
            if self.approval.root_node_id in (None, node.node_token):
                return True
            parent = node.parent_node_token
            if parent == "":
                return False
            seen.add(node.node_token)
            if parent is None or parent in seen:
                raise CloudSourceError("source_unavailable")
            node = self._node(parent)
            if node.node_type != "origin" or node.space_id != self.approval.space_id:
                raise CloudSourceError("source_unavailable")
        raise CloudSourceError("source_unavailable")

    def resolve(self, url: str) -> CloudTarget:
        clean = self.approval.clean_link(url)
        _, kind, token = urlsplit(clean).path.split("/")
        try:
            node = self._node(token, by_object=kind == "docx")
        except _RemoteUnavailable as exc:
            if exc.node_missing:
                raise CloudSourceError("source_out_of_scope") from None
            raise
        if node.node_type == "shortcut":
            if (
                not self._in_scope(node)
                or node.origin_space_id != self.approval.space_id
                or not node.origin_node_token
            ):
                raise CloudSourceError("source_out_of_scope")
            origin = self._node(node.origin_node_token)
            if origin.obj_token != node.obj_token or origin.node_type != "origin":
                raise CloudSourceError("source_unavailable")
            node = origin
        if node.obj_type != "docx" or not valid_identifier(node.obj_token):
            raise CloudSourceError("source_out_of_scope")
        target = CloudTarget(
            node_id=node.node_token,
            object_id=node.obj_token,
            url=f"https://{self.approval.share_host}/wiki/{node.node_token}",
        )
        if not self._in_scope(node):
            raise CloudSourceError("source_out_of_scope", target=target)
        return target

    def _scope_is_readable(self) -> None:
        if self.approval.root_node_id is not None:
            root = self._node(self.approval.root_node_id)
            if root.space_id == self.approval.space_id and root.node_type == "origin":
                return
        else:
            space = self._request(f"/wiki/v2/spaces/{self.approval.space_id}").get(
                "space"
            )
            if str(_record(space).get("space_id")) == self.approval.space_id:
                return
        raise CloudSourceError("source_unavailable")

    def inspect(self, target: CloudTarget) -> tuple[int, str]:
        """Prove the real object is still in scope and the reader group can read."""
        try:
            node = self._node(target.node_id)
        except _RemoteUnavailable as exc:
            if exc.node_missing:
                self._scope_is_readable()
                raise CloudSourceError("source_access_revoked") from None
            raise
        if (
            node.node_type != "origin"
            or node.obj_type != "docx"
            or node.obj_token != target.object_id
            or not valid_identifier(target.object_id)
            or not self._in_scope(node)
        ):
            raise CloudSourceError("source_access_revoked")
        try:
            metadata = self._request(f"/docx/v1/documents/{target.object_id}").get(
                "document"
            )
        except _RemoteUnavailable as exc:
            if exc.document_missing:
                self._scope_is_readable()
                raise CloudSourceError("source_access_revoked") from None
            raise
        document = _record(metadata)
        revision = document.get("revision_id")
        title = document.get("title")
        if (
            document.get("document_id") != target.object_id
            or type(revision) is not int
            or not 0 < revision < 2**63
            or not isinstance(title, str)
        ):
            raise CloudSourceError("source_unavailable")
        self._require_audience(target)
        return revision, title.replace("\x00", "").strip()[:512] or "云文档"

    def _require_audience(self, target: CloudTarget) -> None:
        response = self._request(
            f"/drive/v1/permissions/{target.object_id}/members", params={"type": "docx"}
        )
        if response.get("has_more", False) is not False or response.get("page_token"):
            raise CloudSourceError("source_unavailable")
        approved = False
        for item in _items(response.get("items")):
            member = _record(item)
            values = [member.get(key) for key in ("member_id", "member_type", "perm")]
            if any(not isinstance(value, str) for value in values):
                raise CloudSourceError("source_unavailable")
            member_id, member_type, permission = values
            approved |= (
                member_id == self.approval.reader_group_id
                and member_type == "openchat"
                and permission in ("view", "edit", "full_access")
            )
        if not approved:
            raise CloudSourceError("source_access_revoked")

    def read(self, target: CloudTarget) -> CloudSnapshot:
        for _ in range(2):
            revision, title = self.inspect(target)
            try:
                blocks = self._blocks(target.object_id, revision)
            except _RemoteUnavailable:
                if self.inspect(target) != (revision, title):
                    continue
                raise
            if self.inspect(target) == (revision, title):
                sections, warnings = _sections(target.object_id, blocks)
                return CloudSnapshot(revision, title, sections, warnings)
        raise CloudSourceError("source_changed")

    def _blocks(self, object_id: str, revision: int) -> dict[str, dict[str, Any]]:
        params = {"document_revision_id": str(revision), "page_size": "200"}
        seen_cursors: set[str] = set()
        blocks: dict[str, dict[str, Any]] = {}
        total = 0
        for _ in range(_MAX_PAGES):
            page = self._request(
                f"/docx/v1/documents/{object_id}/blocks", params=params
            )
            items = _items(page.get("items"))
            if type(page.get("has_more")) is not bool:
                raise CloudSourceError("source_unavailable")
            for item in items:
                data = _record(item)
                try:
                    block = _Block.model_validate(data)
                except ValidationError:
                    raise CloudSourceError("source_unavailable") from None
                if not valid_identifier(block.block_id) or block.block_id in blocks:
                    raise CloudSourceError("source_unavailable")
                blocks[block.block_id] = data
            total += len(json.dumps(items, ensure_ascii=False).encode())
            if total > _MAX_BYTES:
                raise CloudSourceError("parse_limit")
            if not page["has_more"]:
                return blocks
            cursor = page.get("page_token")
            if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                raise CloudSourceError("source_unavailable")
            seen_cursors.add(cursor)
            params["page_token"] = cursor
        raise CloudSourceError("parse_limit")


def _sections(
    object_id: str, blocks: dict[str, dict[str, Any]]
) -> tuple[tuple[DocumentSection, ...], tuple[str, ...]]:
    sections: list[DocumentSection] = []
    headings: list[tuple[int, str]] = []
    seen: set[str] = set()
    stack: list[tuple[str, str | None]] = [(object_id, None)]
    skipped = False
    while stack:
        block_id, parent_id = stack.pop()
        raw = blocks.get(block_id)
        if raw is None or block_id in seen:
            raise CloudSourceError("source_unavailable")
        block = _Block.model_validate(raw)
        if parent_id is not None and block.parent_id != parent_id:
            raise CloudSourceError("source_unavailable")
        if parent_id is None and (
            block.parent_id or not isinstance(raw.get("page"), dict)
        ):
            raise CloudSourceError("source_unavailable")
        seen.add(block_id)
        stack.extend((child, block_id) for child in reversed(block.children))
        key = next((name for name in _TEXT_KEYS if name in raw), None)
        if key is None:
            skipped |= not block.children and parent_id is not None
            continue
        text_block = _record(raw[key])
        elements = _items(text_block.get("elements"))
        pieces: list[str] = []
        for element in elements:
            run = _record(element).get("text_run")
            if run is None:
                skipped = True
                pieces.append(" ")
                continue
            content = _record(run).get("content")
            if not isinstance(content, str):
                raise CloudSourceError("source_unavailable")
            pieces.append(content)
        content = "".join(pieces).replace("\x00", "").strip()
        if not content:
            continue
        if key.startswith("heading"):
            level = int(key[-1])
            while headings and headings[-1][0] >= level:
                headings.pop()
            headings.append((level, content))
        sections.append(
            DocumentSection(
                tuple(value for _, value in headings),
                content,
                "heading" if key.startswith("heading") else "paragraph",
                {"kind": CLOUD_SOURCE_TYPE, "block_ids": [block_id]},
            )
        )
    if seen != blocks.keys():
        raise CloudSourceError("source_unavailable")
    warnings = ("已跳过无法提取正文的块或富文本元素。",) if skipped else ()
    return tuple(sections), warnings
