"""Readiness behavior for valid empty published indexes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rag_anchor.rag.readiness import probe_readiness


@dataclass
class _KnowledgeBase:
    id: str = "default"
    status: str = "active"
    active_index_version_id: str | None = "empty-index"


@dataclass
class _IndexVersion:
    id: str = "empty-index"
    knowledge_base_id: str = "default"
    status: str = "active"
    embedding_version: str = "fake-v1"
    model_key: str = "fake-hash-v1"


class _Rows:
    def all(self) -> list[Any]:
        return []


class _Session:
    def get(self, model: type[Any], identifier: str) -> Any:
        if model.__name__ == "KnowledgeBase":
            return _KnowledgeBase() if identifier == "default" else None
        if model.__name__ == "IndexVersion":
            return _IndexVersion() if identifier == "empty-index" else None
        return None

    def scalar(self, _statement: Any) -> int:
        return 0

    def scalars(self, _statement: Any) -> _Rows:
        return _Rows()


def test_empty_active_index_is_ready() -> None:
    result = probe_readiness(_Session(), knowledge_base_id="default")  # type: ignore[arg-type]

    assert result.http_status == 200
    assert result.code == 10000
    assert result.status == "ok"
