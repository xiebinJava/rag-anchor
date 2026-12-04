"""Tests for Markdown/TXT parsing and content hashing."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from rag_anchor.documents.models import SourceDocument
from rag_anchor.documents.parsers import (
    EmptyDocumentError,
    MarkdownParser,
    PlainTextParser,
    UnsupportedDocumentError,
    content_hash,
    parse_source,
    parser_for_external_id,
)


def _source(
    *,
    external_id: str = "doc.md",
    content: str,
    title: str = "",
) -> SourceDocument:
    return SourceDocument(
        source_type="local_file",
        external_id=external_id,
        title=title,
        source_url=f"file://{external_id}",
        content=content,
        source_updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        metadata={"path": external_id},
    )


def test_markdown_parser_splits_headings_paragraphs_code_tables_and_lists() -> None:
    content = """# Title

Intro paragraph.

## Section A

Body under A.

```python
print("hi")
```

| col |
| --- |
| val |

- item one
- item two
"""
    parsed = MarkdownParser().parse(_source(content=content, title="Title"))
    assert parsed.title == "Title"
    assert parsed.content_hash == content_hash(content)
    kinds = [section.kind for section in parsed.sections]
    assert "paragraph" in kinds
    assert "code" in kinds
    assert "table" in kinds
    assert "list" in kinds
    heading_paths = [section.heading_path for section in parsed.sections]
    assert ("Title", "Section A") in heading_paths or any(
        "Section A" in path for path in heading_paths
    )


def test_markdown_heading_keeps_adjacent_body_text() -> None:
    content = "# Alpha\n\nAdjacent body text lives here.\n"
    parsed = MarkdownParser().parse(_source(content=content))
    assert parsed.sections
    assert parsed.sections[0].text == "Adjacent body text lives here."
    assert parsed.sections[0].heading_path == ("Alpha",)


def test_plain_text_parser_splits_paragraphs() -> None:
    content = "First paragraph.\n\nSecond paragraph.\n"
    parsed = PlainTextParser().parse(_source(external_id="note.txt", content=content))
    assert len(parsed.sections) == 2
    assert parsed.sections[0].kind == "paragraph"


def test_empty_file_fails() -> None:
    with pytest.raises(EmptyDocumentError):
        MarkdownParser().parse(_source(content="   \n"))


def test_unsupported_extension_fails() -> None:
    with pytest.raises(UnsupportedDocumentError):
        parser_for_external_id("secret.pdf")


def test_parse_source_dispatches_by_extension() -> None:
    md = parse_source(_source(content="# Hi\n\nBody\n"))
    assert md.sections
    txt = parse_source(_source(external_id="a.txt", content="hello\n\nworld\n"))
    assert len(txt.sections) == 2


def test_content_hash_is_stable() -> None:
    assert content_hash("abc") == content_hash("abc")
    assert content_hash("abc") != content_hash("abcd")
