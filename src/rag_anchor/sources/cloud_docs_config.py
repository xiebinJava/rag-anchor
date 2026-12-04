"""Deployment approvals for the optional cloud document connector."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, ValidationError

CloudLinkType = Literal["docx", "wiki"]
_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,160}")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}")
_LINK_PATH = re.compile(r"/(docx|wiki)/([A-Za-z0-9_-]{1,160})/?")


def valid_identifier(value: object) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class CloudApproval:
    knowledge_base_id: str
    namespace: str
    share_host: str
    space_id: str
    root_node_id: str | None
    reader_group_id: str
    link_types: tuple[CloudLinkType, ...]

    def __post_init__(self) -> None:
        if (
            not self.knowledge_base_id
            or not valid_identifier(self.namespace)
            or not _HOST.fullmatch(self.share_host)
            or not valid_identifier(self.space_id)
            or (
                self.root_node_id is not None
                and not valid_identifier(self.root_node_id)
            )
            or not valid_identifier(self.reader_group_id)
            or not self.link_types
        ):
            raise ValueError("invalid cloud document approval")

    def clean_link(self, url: str) -> str:
        if len(url) > 2048 or any(ord(character) <= 32 for character in url):
            raise ValueError("unsupported cloud document link")
        parts = urlsplit(url)
        match = _LINK_PATH.fullmatch(parts.path)
        if (
            parts.scheme != "https"
            or parts.netloc.lower() != self.share_host
            or match is None
            or match[1] not in self.link_types
        ):
            raise ValueError("unsupported cloud document link")
        return f"https://{self.share_host}/{match[1]}/{match[2]}"


@dataclass(frozen=True, slots=True)
class CloudDocsSettings:
    api_origin: str
    app_id: str = field(repr=False)
    app_secret: str = field(repr=False)
    gateway_key: str = field(repr=False)
    approvals: tuple[CloudApproval, ...]

    def __post_init__(self) -> None:
        if (
            not self.api_origin.startswith("https://")
            or not _HOST.fullmatch(self.api_origin.removeprefix("https://"))
            or not self.app_id
            or not self.app_secret
            or len(self.gateway_key) < 32
            or not all(33 <= ord(character) <= 126 for character in self.gateway_key)
            or not self.approvals
            or len({item.knowledge_base_id for item in self.approvals})
            != len(self.approvals)
        ):
            raise ValueError("invalid cloud document connector configuration")

    def approval(self, knowledge_base_id: str) -> CloudApproval | None:
        return next(
            (a for a in self.approvals if a.knowledge_base_id == knowledge_base_id),
            None,
        )

    def worker_key(self) -> str:
        approvals = sorted(
            (self.scope_key(approval), sorted(approval.link_types))
            for approval in self.approvals
        )
        return hashlib.sha256(json.dumps(approvals).encode()).hexdigest()

    def scope_key(self, approval: CloudApproval) -> str:
        value = (
            self.api_origin,
            self.app_id,
            approval.knowledge_base_id,
            approval.namespace,
            approval.share_host,
            approval.space_id,
            approval.root_node_id,
            approval.reader_group_id,
        )
        return hashlib.sha256(json.dumps(value).encode()).hexdigest()


class _ApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    knowledge_base_id: str
    namespace: str
    share_host: str
    space_id: str
    root_node_id: str | None
    reader_group_id: str
    link_types: tuple[CloudLinkType, ...]


def load_cloud_docs_settings() -> CloudDocsSettings | None:
    prefix = "RAG_ANCHOR_CLOUD_DOCS_"
    enabled = os.environ.get(f"{prefix}ENABLED", "").lower() in {"1", "true", "yes"}
    if not enabled:
        return None
    try:
        approvals = tuple(
            CloudApproval(**_ApprovalInput.model_validate(item).model_dump())
            for item in json.loads(os.environ[f"{prefix}APPROVALS"])
        )
        return CloudDocsSettings(
            api_origin=os.environ[f"{prefix}API_ORIGIN"].rstrip("/"),
            app_id=os.environ[f"{prefix}APP_ID"],
            app_secret=os.environ[f"{prefix}APP_SECRET"],
            gateway_key=os.environ[f"{prefix}GATEWAY_KEY"],
            approvals=approvals,
        )
    except (KeyError, ValueError, TypeError, ValidationError):
        raise ValueError("invalid cloud document connector configuration") from None
