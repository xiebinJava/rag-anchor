"""Tests for ChunkConfig validation and structure-aware chunking."""

from __future__ import annotations

import pytest

from rag_anchor.db.repositories import RevisionRecord
from rag_anchor.documents.chunk_config import (
    ChunkConfig,
    RegexWordTokenCounter,
    chunk_config_from_json,
    default_token_counter,
    is_chunk_config_replayable,
    tokenize,
)
from rag_anchor.documents.chunking import StructureChunker
from rag_anchor.documents.models import DocumentSection, ParsedDocument
from rag_anchor.documents.parsers import content_hash


def _parsed(sections: tuple[DocumentSection, ...]) -> ParsedDocument:
    text = "\n\n".join(section.text for section in sections)
    return ParsedDocument(
        external_id="sample.md",
        title="Sample",
        source_url="file://sample.md",
        sections=sections,
        content_hash=content_hash(text),
        metadata={"path": "sample.md"},
    )


def test_chunk_config_rejects_invalid_bounds() -> None:
    with pytest.raises(ValueError):
        ChunkConfig(target_tokens=64, overlap_tokens=64)
    with pytest.raises(ValueError):
        ChunkConfig(target_tokens=900, max_tokens=800)
    with pytest.raises(ValueError):
        ChunkConfig(target_tokens=0)
    with pytest.raises(ValueError):
        ChunkConfig(strategy="sliding")  # type: ignore[arg-type]


def test_chunk_config_hash_changes_when_config_changes() -> None:
    base = ChunkConfig()
    changed = ChunkConfig(target_tokens=256, overlap_tokens=32, max_tokens=400)
    assert base.stable_hash() != changed.stable_hash()
    assert base.stable_hash() == ChunkConfig().stable_hash()


def test_token_counter_is_regex_word_v1_not_character_count() -> None:
    counter = default_token_counter()
    assert isinstance(counter, RegexWordTokenCounter)
    assert counter.algorithm == "regex_word_v1"
    text = "hello world 你好"
    # 2 latin words + 2 CJK chars = 4, not len(text)
    assert counter.count(text) == 4
    assert counter.count(text) != len(text)


def test_structure_chunker_preserves_metadata_and_stable_positions() -> None:
    sections = (
        DocumentSection(
            heading_path=("A",), text="Alpha paragraph one.", kind="paragraph"
        ),
        DocumentSection(
            heading_path=("A",), text="Alpha paragraph two.", kind="paragraph"
        ),
        DocumentSection(
            heading_path=("B",),
            text="```\ncode block\n```",
            kind="code",
        ),
    )
    config = ChunkConfig(
        target_tokens=20,
        overlap_tokens=2,
        min_tokens=3,
        max_tokens=40,
    )
    chunker = StructureChunker(config=config)
    drafts = chunker.chunk(_parsed(sections))
    assert drafts
    assert [draft.position for draft in drafts] == list(range(len(drafts)))
    assert all(
        draft.token_count == RegexWordTokenCounter().count(draft.text)
        for draft in drafts
    )
    assert all("kind" in draft.metadata for draft in drafts)


def test_long_paragraph_is_split_with_overlap() -> None:
    words = " ".join(f"word{i}" for i in range(200))
    sections = (DocumentSection(heading_path=("Long",), text=words, kind="paragraph"),)
    config = ChunkConfig(
        target_tokens=40,
        overlap_tokens=8,
        min_tokens=10,
        max_tokens=50,
    )
    drafts = StructureChunker(config=config).chunk(_parsed(sections))
    assert len(drafts) >= 2
    assert all(draft.token_count <= config.max_tokens for draft in drafts)
    # Changing config changes the chunk plan
    other = ChunkConfig(
        target_tokens=80,
        overlap_tokens=8,
        min_tokens=10,
        max_tokens=100,
    )
    other_drafts = StructureChunker(config=other).chunk(_parsed(sections))
    assert [d.text for d in drafts] != [d.text for d in other_drafts]


def test_code_and_table_prefer_structural_integrity() -> None:
    table = "| a | b |\n| --- | --- |\n| 1 | 2 |"
    code = "```\nline1\nline2\n```"
    sections = (
        DocumentSection(heading_path=("T",), text=table, kind="table"),
        DocumentSection(heading_path=("T",), text=code, kind="code"),
    )
    config = ChunkConfig(
        target_tokens=8,
        overlap_tokens=1,
        min_tokens=2,
        max_tokens=200,
    )
    drafts = StructureChunker(config=config).chunk(_parsed(sections))
    kinds = {draft.metadata.get("kind") for draft in drafts}
    assert "table" in kinds
    assert "code" in kinds


def test_overlap_tokens_apply_between_adjacent_normal_chunks() -> None:
    """Ordinary paragraphs must honor overlap_tokens, not only oversized splits."""

    sections = tuple(
        DocumentSection(
            heading_path=("Guide",),
            text=(
                f"Section {index} explains a distinct topic with several "
                f"standalone tokens numbered {index}a {index}b {index}c {index}d."
            ),
            kind="paragraph",
        )
        for index in range(1, 5)
    )
    with_overlap = ChunkConfig(
        target_tokens=16,
        overlap_tokens=4,
        min_tokens=8,
        max_tokens=40,
    )
    less_overlap = ChunkConfig(
        target_tokens=16,
        overlap_tokens=1,
        min_tokens=8,
        max_tokens=40,
    )
    overlapped = StructureChunker(config=with_overlap).chunk(_parsed(sections))
    lightly = StructureChunker(config=less_overlap).chunk(_parsed(sections))
    assert len(overlapped) >= 2
    assert len(lightly) >= 2
    assert [draft.text for draft in overlapped] != [draft.text for draft in lightly]

    counter = RegexWordTokenCounter()
    for left, right in zip(overlapped, overlapped[1:], strict=False):
        if left.metadata.get("kind") in {"code", "table"}:
            continue
        if right.metadata.get("kind") in {"code", "table"}:
            continue
        left_tokens = tokenize(left.text)
        right_tokens = tokenize(right.text)
        overlap = with_overlap.overlap_tokens
        assert left_tokens[-overlap:] == right_tokens[:overlap]
        assert counter.count(right.text) >= overlap


def test_is_chunk_config_replayable_complete_valid_matching_hash() -> None:
    config = ChunkConfig(target_tokens=200, overlap_tokens=20, max_tokens=300)
    assert (
        is_chunk_config_replayable(config.to_json_dict(), config.stable_hash()) is True
    )


def test_is_chunk_config_replayable_null_json() -> None:
    assert is_chunk_config_replayable(None, "a" * 64) is False


def test_is_chunk_config_replayable_incomplete_json() -> None:
    incomplete = {"target_tokens": 200, "strategy": "structure"}
    assert is_chunk_config_replayable(incomplete, "a" * 64) is False


def test_is_chunk_config_replayable_wrong_type_json() -> None:
    bad = {
        "target_tokens": "not-an-int-that-validates",
        "overlap_tokens": 20,
        "min_tokens": 10,
        "max_tokens": 300,
        "strategy": "structure",
        "token_counter": "regex_word_v1",
    }
    assert is_chunk_config_replayable(bad, "a" * 64) is False
    assert is_chunk_config_replayable(["not", "a", "mapping"], "a" * 64) is False


def test_chunk_config_from_json_rejects_missing_strategy() -> None:
    payload = {
        "target_tokens": 200,
        "overlap_tokens": 20,
        "min_tokens": 10,
        "max_tokens": 300,
        "token_counter": "regex_word_v1",
    }
    try:
        chunk_config_from_json(payload)
        raise AssertionError("expected KeyError for missing strategy")
    except KeyError:
        pass
    assert is_chunk_config_replayable(payload, "a" * 64) is False


def test_chunk_config_from_json_rejects_missing_token_counter() -> None:
    payload = {
        "target_tokens": 200,
        "overlap_tokens": 20,
        "min_tokens": 10,
        "max_tokens": 300,
        "strategy": "structure",
    }
    try:
        chunk_config_from_json(payload)
        raise AssertionError("expected KeyError for missing token_counter")
    except KeyError:
        pass
    assert is_chunk_config_replayable(payload, "a" * 64) is False


def test_chunk_config_from_json_rejects_stringy_ints() -> None:
    payload = {
        "target_tokens": "512",
        "overlap_tokens": 64,
        "min_tokens": 80,
        "max_tokens": 800,
        "strategy": "structure",
        "token_counter": "regex_word_v1",
    }
    try:
        chunk_config_from_json(payload)
        raise AssertionError("expected TypeError for stringy int")
    except TypeError:
        pass
    assert is_chunk_config_replayable(payload, "a" * 64) is False


def test_chunk_config_from_json_rejects_wrong_token_counter() -> None:
    payload = {
        "target_tokens": 200,
        "overlap_tokens": 20,
        "min_tokens": 10,
        "max_tokens": 300,
        "strategy": "structure",
        "token_counter": "cl100k_base",
    }
    try:
        chunk_config_from_json(payload)
        raise AssertionError("expected ValueError for wrong token_counter")
    except ValueError as exc:
        assert "token_counter" in str(exc)
    assert is_chunk_config_replayable(payload, "a" * 64) is False


def test_is_chunk_config_replayable_hash_mismatch() -> None:
    config = ChunkConfig(target_tokens=200, overlap_tokens=20, max_tokens=300)
    assert is_chunk_config_replayable(config.to_json_dict(), "b" * 64) is False


def test_revision_record_config_replayable_matches_helper() -> None:
    config = ChunkConfig(target_tokens=180, overlap_tokens=18, max_tokens=280)
    good = RevisionRecord(
        id="rev-r1",
        document_id="doc-r1",
        content_hash="abc",
        chunk_config_hash=config.stable_hash(),
        status="ready",
        chunk_config_json=config.to_json_dict(),
    )
    assert good.config_replayable is True
    bad = RevisionRecord(
        id="rev-r2",
        document_id="doc-r1",
        content_hash="abc",
        chunk_config_hash=config.stable_hash(),
        status="ready",
        chunk_config_json={"target_tokens": 180},
    )
    assert bad.config_replayable is False
    null_json = RevisionRecord(
        id="rev-r3",
        document_id="doc-r1",
        content_hash="abc",
        chunk_config_hash=config.stable_hash(),
        status="ready",
        chunk_config_json=None,
    )
    assert null_json.config_replayable is False
