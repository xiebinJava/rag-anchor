"""Local filesystem ingestion source that emits SourceDocument values."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from rag_anchor.documents.models import SourceDocument
from rag_anchor.documents.parsers import SUPPORTED_EXTENSIONS, UnsupportedDocumentError


class IngestionSource(Protocol):
    """Provide SourceDocument values for the ingestion pipeline.

    Kept separate from ``rag.source.KnowledgeSource`` (which still returns the
    in-memory query ``Document``) so Task 3 does not break the live query path.
    """

    def load_documents(self) -> tuple[SourceDocument, ...]: ...


class PathTraversalError(ValueError):
    """Raised when a path resolves outside the configured root."""


class EncodingError(ValueError):
    """Raised when a source file cannot be decoded as UTF-8."""


@dataclass(frozen=True, slots=True)
class LocalFileSource:
    """Load Markdown/TXT files under a bound root for ingestion.

    Every returned SourceDocument uses ``source_type="local_file"`` and an
    ``external_id`` that is the POSIX path relative to ``root``.
    """

    root: Path

    def load_documents(self) -> tuple[SourceDocument, ...]:
        root = self.root.expanduser().resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"Local file root does not exist: {root}")

        documents: list[SourceDocument] = []
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            resolved = path.resolve()
            try:
                resolved.relative_to(root)
            except ValueError as exc:
                raise PathTraversalError(
                    f"path escapes configured root: {resolved} (root={root})"
                ) from exc
            documents.append(self._load_one(root, resolved))
        return tuple(documents)

    def load_one(self, relative_or_absolute: Path | str) -> SourceDocument:
        """Load a single file, rejecting path traversal outside root."""

        root = self.root.expanduser().resolve()
        candidate = Path(relative_or_absolute)
        if not candidate.is_absolute():
            candidate = root / candidate
        resolved = candidate.resolve()
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise PathTraversalError(
                f"path escapes configured root: {resolved} (root={root})"
            ) from exc
        if not resolved.is_file():
            raise FileNotFoundError(f"file not found under root: {resolved}")
        if resolved.suffix.lower() not in SUPPORTED_EXTENSIONS:
            raise UnsupportedDocumentError(
                f"unsupported document type for path={resolved}"
            )
        return self._load_one(root, resolved)

    def _load_one(self, root: Path, path: Path) -> SourceDocument:
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise PathTraversalError(
                f"path escapes configured root: {path} (root={root})"
            ) from exc
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise EncodingError(f"invalid UTF-8 in {path}") from exc

        relative = path.relative_to(root).as_posix()
        title = _title_for(path, content)
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
        return SourceDocument(
            source_type="local_file",
            external_id=relative,
            title=title,
            source_url=f"file://{relative}",
            content=content,
            source_updated_at=mtime,
            metadata={"path": relative, "suffix": path.suffix.lower()},
        )


def _title_for(path: Path, content: str) -> str:
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped.removeprefix("# ").strip()
        if stripped:
            return stripped[:120]
    return path.stem
