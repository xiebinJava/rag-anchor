"""Client for the local OCR worker. Document bytes travel over a Unix socket."""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from importlib.metadata import version
from typing import Literal, cast

import httpx

from rag_anchor.documents.models import DocumentSection
from rag_anchor.jobs.retry import PermanentJobError, RetryableJobError
from rag_anchor.uploads.binary import (
    BinaryInput,
    BinaryParseError,
    BinaryPreview,
    PdfOcrSummary,
    PdfPages,
    make_document_preview,
    pdf_section,
    read_pdf_in_subprocess,
)

PDF_OCR_POLICY = "auto-v1"
PDF_CONTENT_TYPE = "application/pdf"
MAX_SEARCHABLE_PDF_BYTES = 20 * 1024 * 1024
PDF_OCR_TIMEOUT_SECONDS = 300.0
OCR_ENGINE_VERSION = re.compile(
    r"ocrmypdf/[0-9][0-9A-Za-z.+~-]{0,31}\+tesseract/[0-9][0-9A-Za-z.+~-]{0,31}"
)
OcrFailure = Literal[
    "ocr_failed",
    "ocr_no_text",
    "ocr_signed_pdf",
    "ocr_input_too_large",
    "ocr_output_too_large",
    "ocr_timeout",
]


class OcrError(PermanentJobError):
    def __init__(self, reason: OcrFailure) -> None:
        super().__init__(reason)
        self.reason = reason


class OcrUnavailable(RetryableJobError):
    reason = "ocr_unavailable"

    def __init__(self) -> None:
        super().__init__(self.reason)


@dataclass(frozen=True, slots=True)
class OcrResult:
    content: bytes
    engine: str


async def _read_body(
    response: httpx.Response, limit: int, over_limit: OcrFailure
) -> bytes:
    output = bytearray()
    async for chunk in response.aiter_raw(chunk_size=min(64 * 1024, limit)):
        if len(output) + len(chunk) > limit:
            raise OcrError(over_limit)
        output.extend(chunk)
    return bytes(output)


async def _size_rejection(response: httpx.Response) -> OcrFailure:
    if response.headers.get("Content-Type") != "application/json":
        return "ocr_failed"
    try:
        payload: object = json.loads(await _read_body(response, 1024, "ocr_failed"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return "ocr_failed"
    if isinstance(payload, dict):
        reason = cast(dict[str, object], payload).get("reason")
        if reason == "ocr_input_too_large":
            return "ocr_input_too_large"
        if reason == "ocr_output_too_large":
            return "ocr_output_too_large"
    return "ocr_failed"


async def _request(socket: str, content: bytes, pages: tuple[int, ...]) -> OcrResult:
    received_headers = False
    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=socket),
                timeout=httpx.Timeout(5, read=None),
                trust_env=False,
            ) as client,
            client.stream(
                "POST",
                "http://ocr/ocr",
                content=content,
                headers={
                    "Content-Type": PDF_CONTENT_TYPE,
                    "X-OCR-Pages": ",".join(map(str, pages)),
                    "Accept-Encoding": "identity",
                },
            ) as response,
        ):
            received_headers = True
            if response.status_code == 503:
                raise OcrUnavailable()
            if response.status_code == 504:
                raise OcrError("ocr_timeout")
            if response.status_code == 413:
                raise OcrError(await _size_rejection(response))
            engine = response.headers.get("X-OCR-Engine", "")
            if (
                response.status_code != 200
                or response.headers.get("Content-Type") != PDF_CONTENT_TYPE
                or not OCR_ENGINE_VERSION.fullmatch(engine)
            ):
                raise OcrError("ocr_failed")
            output = await _read_body(
                response, MAX_SEARCHABLE_PDF_BYTES, "ocr_output_too_large"
            )
            if not output.startswith(b"%PDF-"):
                raise OcrError("ocr_failed")
            return OcrResult(output, engine)
    except (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError):
        if received_headers:
            raise OcrError("ocr_failed") from None
        raise OcrUnavailable() from None


def convert_pdf(
    socket: str | None,
    content: bytes,
    pages: tuple[int, ...],
    *,
    timeout_seconds: float,
    checkpoint: Callable[[], None],
) -> OcrResult:
    if socket is None:
        raise OcrUnavailable()

    async def wait_for_ocr() -> OcrResult:
        task = asyncio.create_task(_request(socket, content, pages))
        try:
            async with asyncio.timeout(min(timeout_seconds, PDF_OCR_TIMEOUT_SECONDS)):
                while not task.done():
                    checkpoint()
                    await asyncio.wait({task}, timeout=0.3)
                checkpoint()
                return task.result()
        except TimeoutError:
            raise OcrError("ocr_timeout") from None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    return asyncio.run(wait_for_ocr())


def _verify_copy(native: PdfPages, converted: PdfPages) -> None:
    if len(converted.pages) != len(native.pages):
        raise OcrError("ocr_failed")
    for source, output in zip(native.pages, converted.pages, strict=True):
        if (
            source.rotation != output.rotation
            or not math.isclose(source.width, output.width, rel_tol=0, abs_tol=0.01)
            or not math.isclose(source.height, output.height, rel_tol=0, abs_tol=0.01)
            or (source.kind == "text" and source.text.split() != output.text.split())
        ):
            raise OcrError("ocr_failed")


def prepare_pdf_preview(
    spec: BinaryInput,
    content: bytes,
    *,
    recognize: Callable[[tuple[int, ...]], OcrResult],
    checkpoint: Callable[[], None],
) -> tuple[BinaryPreview, bytes | None]:
    native = read_pdf_in_subprocess(content, checkpoint=checkpoint)
    candidate_pages = native.candidate_pages
    summary: PdfOcrSummary | None = None
    recognized: dict[int, str] = {}
    attachment: bytes | None = None
    if candidate_pages:
        if native.signed:
            raise OcrError("ocr_signed_pdf")
        copy = recognize(candidate_pages)
        try:
            converted = read_pdf_in_subprocess(copy.content, checkpoint=checkpoint)
        except BinaryParseError:
            raise OcrError("ocr_failed") from None
        _verify_copy(native, converted)
        recognized = {
            number: converted.pages[number - 1].text
            for number in candidate_pages
            if converted.pages[number - 1].kind == "text"
        }
        summary = PdfOcrSummary(
            engine=copy.engine,
            candidate_pages=candidate_pages,
            recognized_pages=tuple(recognized),
            unread_pages=tuple(
                number for number in candidate_pages if number not in recognized
            ),
        )
        if recognized:
            attachment = copy.content

    sections: list[DocumentSection] = []
    warnings: list[str] = []
    for number, page in enumerate(native.pages, 1):
        if text := (page.text or recognized.get(number)):
            sections.append(pdf_section(number, text))
        elif page.kind == "unreadable":
            warnings.append(f"第 {number} 页读取失败。")
        elif page.kind == "empty":
            warnings.append(f"第 {number} 页未提取到文字。")
    if not sections:
        if summary is not None:
            raise OcrError("ocr_no_text")
        if any(page.kind == "unreadable" for page in native.pages):
            raise BinaryParseError("invalid_document")
    checkpoint()
    return make_document_preview(
        import_id=spec.import_id,
        title=spec.title,
        chunk_config=spec.chunk_config,
        sections=tuple(sections),
        parser_version=f"pypdf/{version('pypdf')}:{'ocr-v1' if summary else '1'}",
        warnings=warnings,
        pdf_ocr=summary,
    ), attachment
