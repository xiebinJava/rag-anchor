"""Run a single bounded OCR command inside the isolated PDF OCR container."""

from __future__ import annotations

import asyncio
import errno
import os
import re
import signal
import socket
import stat
import subprocess
from collections.abc import Coroutine
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from rag_anchor.uploads.binary import MAX_PDF_PAGES
from rag_anchor.uploads.pdf_ocr import (
    MAX_SEARCHABLE_PDF_BYTES,
    OCR_ENGINE_VERSION,
    PDF_CONTENT_TYPE,
    PDF_OCR_TIMEOUT_SECONDS,
)

_QPDF = ("/usr/bin/qpdf",)
_OCRMYPDF = ("/usr/bin/ocrmypdf",)
_TESSERACT = "/usr/bin/tesseract"
_OCR_OPTIONS = (
    "--output-type",
    "pdf",
    "--optimize",
    "0",
    "--skip-text",
    "--jobs",
    "1",
    "--tesseract-timeout",
    "35",
    "--skip-big",
    "40",
    "--max-image-mpixels",
    "40",
    "--pdf-renderer",
    "sandwich",
    "-l",
    "chi_sim+eng",
)


class _Rejected(Exception):
    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason

    def response(self) -> JSONResponse:
        return JSONResponse({"reason": self.reason}, status_code=self.status)


def _pages(header: str) -> tuple[int, ...]:
    if len(header) > 4 * MAX_PDF_PAGES or not re.fullmatch(
        r"[1-9][0-9]{0,2}(,[1-9][0-9]{0,2})*", header
    ):
        raise _Rejected(400, "invalid_pages")
    pages = tuple(map(int, header.split(",")))
    if pages[-1] > MAX_PDF_PAGES or tuple(sorted(set(pages))) != pages:
        raise _Rejected(400, "invalid_pages")
    return pages


async def _stop(process: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        async with asyncio.timeout(2):
            await process.wait()
    except TimeoutError:
        pass
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    await process.wait()


async def _run(
    command: tuple[str, ...], folder: Path, *, capture: bool = False
) -> bytes:
    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env={**os.environ, "TMPDIR": str(folder), "OMP_THREAD_LIMIT": "1"},
        )
    )
    try:
        process = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        await _stop(await spawn)
        raise
    try:
        stdout, _ = await process.communicate()
    except asyncio.CancelledError:
        await _stop(process)
        raise
    if process.returncode != 0:
        raise _Rejected(422, "ocr_failed")
    return stdout or b""


async def _receive_source(request: Request, source: Path, max_bytes: int) -> None:
    size = 0
    with source.open("wb") as output:
        async for chunk in request.stream():
            size += len(chunk)
            if size > max_bytes:
                raise _Rejected(413, "ocr_input_too_large")
            output.write(chunk)
    with source.open("rb") as input_file:
        if input_file.read(5) != b"%PDF-":
            raise _Rejected(400, "invalid_pdf")


async def _recognize(
    source: Path,
    pages: tuple[int, ...],
    count_command: tuple[str, ...],
    ocr_command: tuple[str, ...],
) -> bytes:
    count = await _run(
        (*count_command, "--warning-exit-0", "--show-npages", str(source)),
        source.parent,
        capture=True,
    )
    try:
        page_count = int(count.strip())
    except ValueError:
        raise _Rejected(422, "ocr_failed") from None
    if not pages[-1] <= page_count <= MAX_PDF_PAGES:
        raise _Rejected(400, "invalid_pages")
    output = source.with_name("searchable.pdf")
    await _run(
        (
            *ocr_command,
            *_OCR_OPTIONS,
            "--pages",
            ",".join(map(str, pages)),
            str(source),
            str(output),
        ),
        source.parent,
    )
    with output.open("rb") as file:
        content = file.read(MAX_SEARCHABLE_PDF_BYTES + 1)
    if len(content) > MAX_SEARCHABLE_PDF_BYTES:
        raise _Rejected(413, "ocr_output_too_large")
    if not content.startswith(b"%PDF-"):
        raise _Rejected(422, "ocr_failed")
    return content


async def _while_connected(
    request: Request, operation: Coroutine[Any, Any, bytes]
) -> bytes:
    async def wait_for_disconnect() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    task = asyncio.create_task(operation)
    disconnect = asyncio.create_task(wait_for_disconnect())
    try:
        done, _ = await asyncio.wait(
            {task, disconnect}, return_when=asyncio.FIRST_COMPLETED
        )
        if task in done:
            return task.result()
        raise ClientDisconnect()
    finally:
        disconnect.cancel()
        task.cancel()
        cleanup = asyncio.gather(disconnect, task, return_exceptions=True)
        cancelled: asyncio.CancelledError | None = None
        # The server deadline may fire while handling a client disconnect.
        # Keep the slot and temporary files until the child has been reaped.
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError as exc:
                cancelled = exc
        if cancelled is not None:
            raise cancelled


def create_ocr_app(
    *,
    max_bytes: int,
    engine_version: str,
    ocr_command: tuple[str, ...] = _OCRMYPDF,
    count_command: tuple[str, ...] = _QPDF,
) -> Starlette:
    if max_bytes < 1 or not OCR_ENGINE_VERSION.fullmatch(engine_version):
        raise ValueError("invalid OCR worker configuration")
    slot = asyncio.Lock()

    async def ready(_request: Request) -> Response:
        return Response(status_code=200)

    async def ocr(request: Request) -> Response:
        if slot.locked():
            return _Rejected(503, "ocr_unavailable").response()
        async with slot:
            try:
                if request.headers.get("Content-Type") != PDF_CONTENT_TYPE:
                    raise _Rejected(400, "invalid_content_type")
                pages = _pages(request.headers.get("X-OCR-Pages", ""))
                async with asyncio.timeout(PDF_OCR_TIMEOUT_SECONDS):
                    with TemporaryDirectory(prefix="pdf-ocr-") as directory:
                        source = Path(directory) / "source.pdf"
                        await _receive_source(request, source, max_bytes)
                        result = await _while_connected(
                            request,
                            _recognize(source, pages, count_command, ocr_command),
                        )
                return Response(
                    result,
                    media_type=PDF_CONTENT_TYPE,
                    headers={"X-OCR-Engine": engine_version},
                )
            except _Rejected as exc:
                return exc.response()
            except ClientDisconnect:
                return Response(status_code=499)
            except TimeoutError:
                return _Rejected(504, "ocr_timeout").response()
            except OSError:
                return _Rejected(422, "ocr_failed").response()

    return Starlette(
        routes=[
            Route("/ready", ready, methods=["GET"]),
            Route("/ocr", ocr, methods=["POST"]),
        ]
    )


def _engine_version() -> str:
    def info(command: list[str]) -> str:
        return subprocess.check_output(
            command, stderr=subprocess.DEVNULL, text=True, timeout=10
        ).strip()

    pdf_version = info([*_OCRMYPDF, "--version"])
    tesseract_version = info([_TESSERACT, "--version"]).splitlines()[0].split()[1]
    if not {"chi_sim", "eng"} <= set(info([_TESSERACT, "--list-langs"]).splitlines()):
        raise RuntimeError("OCR language packs are unavailable")
    info([*_QPDF, "--version"])
    return f"ocrmypdf/{pdf_version}+tesseract/{tesseract_version}"


def _remove_stale_socket(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(mode):
        raise RuntimeError("OCR path is not a Unix socket")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        if probe.connect_ex(str(path)) != errno.ECONNREFUSED:
            raise RuntimeError("OCR socket is already in use")
    path.unlink()


def main() -> None:
    path = Path(os.environ["RAG_ANCHOR_PDF_OCR_SOCKET"])
    _remove_stale_socket(path)
    app = create_ocr_app(
        max_bytes=int(
            os.environ.get("RAG_ANCHOR_PREVIEW_MAX_BYTES") or 10 * 1024 * 1024
        ),
        engine_version=_engine_version(),
    )
    uvicorn.run(app, uds=str(path), access_log=False)


if __name__ == "__main__":
    main()
