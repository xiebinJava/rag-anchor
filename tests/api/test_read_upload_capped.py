"""Unit tests for admin preview upload size capping (file part only)."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.exceptions import RequestValidationError

from rag_anchor.api.admin import read_upload_capped


class _FakeUploadFile:
    """Minimal async UploadFile stand-in with a controlled byte stream."""

    def __init__(self, payload: bytes, *, chunk_size: int = 8) -> None:
        self._payload = payload
        self._offset = 0
        self._chunk_size = chunk_size
        self.filename = "note.md"
        self.content_type = "text/markdown"
        self.read_calls = 0

    async def read(self, size: int = -1) -> bytes:
        self.read_calls += 1
        if self._offset >= len(self._payload):
            return b""
        take = self._chunk_size if size < 0 else min(size, self._chunk_size)
        out = self._payload[self._offset : self._offset + take]
        self._offset += len(out)
        return out


def test_large_request_content_length_does_not_reject_small_file() -> None:
    """Sibling form fields may inflate request CL; file-part reader must not care."""

    payload = b"small file"
    fake = _FakeUploadFile(payload)

    async def _run() -> bytes:
        return await read_upload_capped(
            fake,  # type: ignore[arg-type]
            max_bytes=32,
        )

    assert asyncio.run(_run()) == payload
    assert fake.read_calls >= 1


def test_stream_oversize_aborts_and_does_not_keep_buffer() -> None:
    max_bytes = 16
    fake = _FakeUploadFile(b"abcdefghijklmnopq", chunk_size=4)  # 17 bytes

    async def _run() -> None:
        with pytest.raises(RequestValidationError) as exc_info:
            await read_upload_capped(
                fake,  # type: ignore[arg-type]
                max_bytes=max_bytes,
            )
        assert fake.read_calls >= 2
        err = exc_info.value.errors()[0]
        assert "upload exceeds max size of 16 bytes" in err["msg"]

    asyncio.run(_run())


def test_stream_within_limit_returns_full_content() -> None:
    payload = b"hello preview"
    fake = _FakeUploadFile(payload, chunk_size=5)

    async def _run() -> bytes:
        return await read_upload_capped(
            fake,  # type: ignore[arg-type]
            max_bytes=64,
        )

    assert asyncio.run(_run()) == payload
