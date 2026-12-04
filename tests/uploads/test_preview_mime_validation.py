"""Unit tests for server-side preview MIME derivation (no database)."""

from __future__ import annotations

# Legacy helper tests: preserve assertions while checking public APIs elsewhere.
# pyright: reportPrivateUsage=false
import pytest

from rag_anchor.uploads.service import (
    PreviewService,
    PreviewValidationError,
    decode_text_upload,
)


def test_media_type_from_extension() -> None:
    assert PreviewService._media_type_for_extension(".md") == "text/markdown"
    assert PreviewService._media_type_for_extension(".markdown") == "text/markdown"
    assert PreviewService._media_type_for_extension(".txt") == "text/plain"


def test_reject_nul_and_pdf_signatures() -> None:
    with pytest.raises(PreviewValidationError, match="NUL"):
        decode_text_upload(b"plain\x00text")
    with pytest.raises(PreviewValidationError, match="PDF"):
        decode_text_upload(b"%PDF-1.7 stream")
    with pytest.raises(PreviewValidationError, match="PDF"):
        decode_text_upload(b"\xef\xbb\xbf%PDF-1.7")
    decode_text_upload(b"# hello\n")
