"""Configuration and version identity for optional RAGAS scoring."""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit

RAGAS_VERSION = "0.4.3"
SCORING_VERSION = "ragas-collections-v2"
CORRECTNESS_WEIGHTS = (0.75, 0.25)


@dataclass(frozen=True, slots=True)
class JudgeSettings:
    base_url: str
    model: str
    version: str
    token: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        url = urlsplit(self.base_url)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
        ):
            raise ValueError("RAGAS scoring requires an HTTP(S) judge base URL")
        if not self.model.strip() or not self.version.strip():
            raise ValueError("RAGAS scoring requires a judge model and version")
