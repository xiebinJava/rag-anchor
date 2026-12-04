"""Sync run domain records."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class SyncRunRecord:
    id: str
    knowledge_base_id: str
    binding_id: str
    job_id: str | None
    status: str
    cursor: str | None
    checkpoint_json: dict[str, Any] | None
    started_at: datetime
    finished_at: datetime | None
    success_count: int
    skip_count: int
    fail_count: int
    error_message: str | None
