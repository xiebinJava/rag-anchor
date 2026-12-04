"""Parsers that turn SourceDocument content into ParsedDocument sections."""

from __future__ import annotations

import hashlib
import re
from typing import Protocol

from rag_anchor.documents.models import DocumentSection, ParsedDocument, SourceDocument

SUPPORTED_EXTENSIONS = frozenset({".md", ".markdown", ".txt"})


class UnsupportedDocumentError(ValueError):
    """Raised when the source type or extension cannot be parsed."""


class EmptyDocumentError(ValueError):
    """Raised when the source has no usable text content."""


class DocumentParser(Protocol):
    """Parse a SourceDocument into structured sections."""

    def parse(self, source: SourceDocument) -> ParsedDocument: ...


def content_hash(content: str) -> str:
    """Stable SHA-256 of UTF-8 content."""

    return hashlib.sha256(content.encode("utf-8")).hexdigest()


REPLACEMENT_TEXT_PARSER_VERSION = "replacement-text:1"


def replacement_text_hash(content: str, file_format: str) -> str:
    parser = "txt" if file_format == "txt" else "markdown"
    return content_hash(f"{REPLACEMENT_TEXT_PARSER_VERSION}:{parser}\0{content}")


def _title_from_content(content: str, fallback: str) -> str:
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped.removeprefix("# ").strip()
        if stripped:
            return stripped[:120]
    return fallback


_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_CODE_FENCE_RE = re.compile(r"^```")
_TABLE_ROW_RE = re.compile(r"^\s*\|.*\|\s*$")
_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")


def _classify_plain_block(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return "paragraph"
    if all(_TABLE_ROW_RE.match(line) for line in lines):
        return "table"
    if all(_LIST_RE.match(line) for line in lines):
        return "list"
    if text.lstrip().startswith("```") and text.rstrip().endswith("```"):
        return "code"
    return "paragraph"


def _split_markdown_blocks(content: str) -> list[tuple[tuple[str, ...], str, str]]:
    """Split markdown into (heading_path, text, kind) blocks."""

    lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    heading_stack: list[tuple[int, str]] = []
    blocks: list[tuple[tuple[str, ...], str, str]] = []
    buffer: list[str] = []
    in_code = False
    code_buffer: list[str] = []

    def heading_path() -> tuple[str, ...]:
        return tuple(title for _, title in heading_stack)

    def flush_buffer() -> None:
        nonlocal buffer
        text = "\n".join(buffer).strip()
        buffer = []
        if not text:
            return
        kind = _classify_plain_block(text)
        blocks.append((heading_path(), text, kind))

    for line in lines:
        if _CODE_FENCE_RE.match(line.strip()):
            if in_code:
                code_buffer.append(line)
                text = "\n".join(code_buffer).strip()
                code_buffer = []
                in_code = False
                if text:
                    blocks.append((heading_path(), text, "code"))
            else:
                flush_buffer()
                in_code = True
                code_buffer = [line]
            continue

        if in_code:
            code_buffer.append(line)
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            flush_buffer()
            level = len(heading.group(1))
            title = heading.group(2).strip()
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, title))
            continue

        if not line.strip():
            flush_buffer()
            continue

        buffer.append(line)

    if in_code and code_buffer:
        text = "\n".join(code_buffer).strip()
        if text:
            blocks.append((heading_path(), text, "code"))
    else:
        flush_buffer()

    return blocks


class MarkdownParser:
    """Parse Markdown sources into headed sections and structural blocks."""

    def parse(self, source: SourceDocument) -> ParsedDocument:
        content = source.content
        if not content or not content.strip():
            raise EmptyDocumentError(
                f"empty document content for external_id={source.external_id}"
            )
        raw_blocks = _split_markdown_blocks(content)
        if not raw_blocks:
            raise EmptyDocumentError(
                f"no parseable sections for external_id={source.external_id}"
            )
        sections = tuple(
            DocumentSection(heading_path=path, text=text, kind=kind)
            for path, text, kind in raw_blocks
        )
        title = source.title.strip() or _title_from_content(content, source.external_id)
        return ParsedDocument(
            external_id=source.external_id,
            title=title,
            source_url=source.source_url,
            sections=sections,
            content_hash=content_hash(content),
            metadata=dict(source.metadata),
        )


class PlainTextParser:
    """Parse plain-text sources into paragraph sections."""

    def parse(self, source: SourceDocument) -> ParsedDocument:
        content = source.content
        if not content or not content.strip():
            raise EmptyDocumentError(
                f"empty document content for external_id={source.external_id}"
            )
        paragraphs = [
            part.strip()
            for part in re.split(r"\n\s*\n", content.replace("\r\n", "\n"))
            if part.strip()
        ]
        if not paragraphs:
            raise EmptyDocumentError(
                f"no parseable sections for external_id={source.external_id}"
            )
        sections = tuple(
            DocumentSection(heading_path=(), text=paragraph, kind="paragraph")
            for paragraph in paragraphs
        )
        title = source.title.strip() or paragraphs[0][:120]
        return ParsedDocument(
            external_id=source.external_id,
            title=title,
            source_url=source.source_url,
            sections=sections,
            content_hash=content_hash(content),
            metadata=dict(source.metadata),
        )


def parser_for_external_id(external_id: str) -> DocumentParser:
    """Select a parser from the source external_id / file suffix."""

    lower = external_id.lower()
    if lower.endswith((".md", ".markdown")):
        return MarkdownParser()
    if lower.endswith(".txt"):
        return PlainTextParser()
    raise UnsupportedDocumentError(
        f"unsupported document type for external_id={external_id}"
    )


def parse_source(source: SourceDocument) -> ParsedDocument:
    """Parse a SourceDocument with the appropriate parser.

    Upload commits use a server-generated UUID ``external_id``; the original
    filename is carried in ``metadata["filename"]`` and must drive parser
    selection.
    """

    hint = source.metadata.get("filename") or source.external_id
    return parser_for_external_id(hint).parse(source)
