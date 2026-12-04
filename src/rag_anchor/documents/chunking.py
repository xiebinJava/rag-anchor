"""Structure-aware chunking for parsed documents."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from rag_anchor.documents.chunk_config import (
    ChunkConfig,
    TokenCounter,
    default_token_counter,
    tokenize,
)
from rag_anchor.documents.models import ChunkDraft, DocumentSection, ParsedDocument


class Chunker(Protocol):
    """Split a ParsedDocument into ordered ChunkDraft values."""

    def chunk(self, document: ParsedDocument) -> tuple[ChunkDraft, ...]: ...


def _split_tokens(text: str) -> list[str]:
    """Return token strings in order using the same regex as RegexWordTokenCounter."""

    return tokenize(text)


def _join_tokens(tokens: list[str]) -> str:
    if not tokens:
        return ""
    parts: list[str] = []
    for index, token in enumerate(tokens):
        if index == 0:
            parts.append(token)
            continue
        prev = tokens[index - 1]
        # CJK / kana / Hangul: no space between; Latin words: space
        if _is_cjk_like(prev) or _is_cjk_like(token):
            parts.append(token)
        else:
            parts.append(" ")
            parts.append(token)
    return "".join(parts)


def _is_cjk_like(token: str) -> bool:
    if not token:
        return False
    code = ord(token[0])
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0xF900 <= code <= 0xFAFF
        or 0x3040 <= code <= 0x309F
        or 0x30A0 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
    )


def _split_oversized(
    text: str,
    *,
    heading_path: tuple[str, ...],
    kind: str,
    config: ChunkConfig,
    counter: TokenCounter,
    base_metadata: dict[str, str],
) -> list[tuple[str, tuple[str, ...], dict[str, str]]]:
    """Split text larger than max_tokens with configured overlap."""

    del counter  # TokenCounter.count is used by callers; split uses tokenize().
    token_list = _split_tokens(text)
    if not token_list:
        return []
    max_tokens = config.max_tokens
    overlap = config.overlap_tokens
    step = max(max_tokens - overlap, 1)
    pieces: list[tuple[str, tuple[str, ...], dict[str, str]]] = []
    start = 0
    while start < len(token_list):
        end = min(start + max_tokens, len(token_list))
        piece_tokens = token_list[start:end]
        piece_text = _join_tokens(piece_tokens)
        meta = {
            **base_metadata,
            "kind": kind,
            "split": "true" if len(token_list) > max_tokens else "false",
        }
        pieces.append((piece_text, heading_path, meta))
        if end >= len(token_list):
            break
        start += step
    return pieces


@dataclass(frozen=True, slots=True)
class StructureChunker:
    """Chunk by headings / paragraphs / lists / code / tables with size bounds."""

    config: ChunkConfig
    token_counter: TokenCounter = default_token_counter()

    def chunk(self, document: ParsedDocument) -> tuple[ChunkDraft, ...]:
        if not document.sections:
            raise ValueError(
                f"cannot chunk document with no sections: {document.external_id}"
            )

        prepared: list[tuple[str, tuple[str, ...], dict[str, str], int]] = []
        for section in document.sections:
            prepared.extend(self._expand_section(section, document))

        if not prepared:
            raise ValueError(
                f"cannot chunk document with empty text: {document.external_id}"
            )

        merged = self._merge_small(prepared)
        drafts: list[ChunkDraft] = []
        for position, (text, heading_path, metadata, token_count) in enumerate(merged):
            if not text.strip():
                continue
            drafts.append(
                ChunkDraft(
                    position=position,
                    text=text,
                    heading_path=heading_path,
                    token_count=token_count,
                    metadata=metadata,
                )
            )
        if not drafts:
            raise ValueError(f"chunking produced no chunks for: {document.external_id}")
        # Re-number positions contiguously after skipping empties
        return tuple(
            ChunkDraft(
                position=index,
                text=draft.text,
                heading_path=draft.heading_path,
                token_count=draft.token_count,
                metadata=dict(draft.metadata),
            )
            for index, draft in enumerate(drafts)
        )

    def _expand_section(
        self, section: DocumentSection, document: ParsedDocument
    ) -> list[tuple[str, tuple[str, ...], dict[str, str], int]]:
        base_meta = {
            **dict(document.metadata),
            "kind": section.kind,
            "external_id": document.external_id,
        }
        token_count = self.token_counter.count(section.text)
        if token_count <= self.config.max_tokens:
            return [(section.text, section.heading_path, base_meta, token_count)]

        # Prefer keeping structural blocks intact; only split when over max.
        pieces = _split_oversized(
            section.text,
            heading_path=section.heading_path,
            kind=section.kind,
            config=self.config,
            counter=self.token_counter,
            base_metadata=base_meta,
        )
        return [
            (text, path, meta, self.token_counter.count(text))
            for text, path, meta in pieces
        ]

    def _merge_small(
        self,
        items: list[tuple[str, tuple[str, ...], dict[str, str], int]],
    ) -> list[tuple[str, tuple[str, ...], dict[str, str], int]]:
        """Merge undersized adjacent blocks under the same heading when possible."""

        if not items:
            return []
        result: list[tuple[str, tuple[str, ...], dict[str, str], int]] = []
        current_text, current_path, current_meta, current_count = items[0]

        for text, path, meta, count in items[1:]:
            kind = meta.get("kind", "paragraph")
            current_kind = current_meta.get("kind", "paragraph")
            can_merge = (
                path == current_path
                and kind not in {"code", "table"}
                and current_kind not in {"code", "table"}
                and current_count < self.config.min_tokens
                and current_count + count <= self.config.target_tokens
            )
            if can_merge:
                separator = (
                    ""
                    if _is_cjk_like(current_text[-1:]) or _is_cjk_like(text[:1])
                    else "\n\n"
                )
                current_text = f"{current_text}{separator}{text}"
                current_count = self.token_counter.count(current_text)
                current_meta = {**current_meta, "merged": "true"}
                continue

            result.append((current_text, current_path, current_meta, current_count))
            current_text, current_path, current_meta, current_count = (
                text,
                path,
                meta,
                count,
            )

        result.append((current_text, current_path, current_meta, current_count))

        # Second pass: pack up to target_tokens under same heading
        packed: list[tuple[str, tuple[str, ...], dict[str, str], int]] = []
        buf_text, buf_path, buf_meta, buf_count = result[0]
        for text, path, meta, count in result[1:]:
            kind = meta.get("kind", "paragraph")
            buf_kind = buf_meta.get("kind", "paragraph")
            can_pack = (
                path == buf_path
                and kind not in {"code", "table"}
                and buf_kind not in {"code", "table"}
                and buf_count + count <= self.config.target_tokens
            )
            if can_pack:
                separator = "\n\n"
                buf_text = f"{buf_text}{separator}{text}"
                buf_count = self.token_counter.count(buf_text)
                buf_meta = {**buf_meta, "packed": "true"}
                continue
            packed.append((buf_text, buf_path, buf_meta, buf_count))
            buf_text, buf_path, buf_meta, buf_count = text, path, meta, count
        packed.append((buf_text, buf_path, buf_meta, buf_count))
        return self._apply_adjacent_overlap(packed)

    def _apply_adjacent_overlap(
        self,
        items: list[tuple[str, tuple[str, ...], dict[str, str], int]],
    ) -> list[tuple[str, tuple[str, ...], dict[str, str], int]]:
        """Prepend overlap from the previous normal chunk onto the next one.

        ``overlap_tokens`` is defined as the shared size between consecutive
        chunks. Oversized splits already overlap internally; this pass covers
        ordinary packed paragraphs where that path never ran.

        Structure-integrity policy: when prepending overlap would push the next
        chunk past ``max_tokens``, that overlap is skipped for the pair so the
        chunk stays within the configured max. ``chunk_overlap`` therefore may
        not apply to every adjacent pair.
        """

        overlap = self.config.overlap_tokens
        if overlap <= 0 or len(items) < 2:
            return items

        result: list[tuple[str, tuple[str, ...], dict[str, str], int]] = [items[0]]
        for text, path, meta, _count in items[1:]:
            kind = meta.get("kind", "paragraph")
            prev_text, _prev_path, prev_meta, _prev_count = result[-1]
            prev_kind = prev_meta.get("kind", "paragraph")
            if kind in {"code", "table"} or prev_kind in {"code", "table"}:
                result.append((text, path, meta, self.token_counter.count(text)))
                continue

            prev_tokens = _split_tokens(prev_text)
            if not prev_tokens:
                result.append((text, path, meta, self.token_counter.count(text)))
                continue

            overlap_tokens = prev_tokens[-overlap:]
            overlap_text = _join_tokens(overlap_tokens)
            current_tokens = _split_tokens(text)
            if current_tokens[: len(overlap_tokens)] == overlap_tokens:
                new_text = text
            else:
                separator = (
                    ""
                    if _is_cjk_like(overlap_text[-1:]) or _is_cjk_like(text[:1])
                    else " "
                )
                new_text = f"{overlap_text}{separator}{text}"

            new_count = self.token_counter.count(new_text)
            if new_count > self.config.max_tokens:
                # Structure integrity: skip overlap rather than exceed max_tokens.
                result.append((text, path, meta, self.token_counter.count(text)))
                continue

            result.append(
                (
                    new_text,
                    path,
                    {**meta, "overlap": "true"},
                    new_count,
                )
            )
        return result
