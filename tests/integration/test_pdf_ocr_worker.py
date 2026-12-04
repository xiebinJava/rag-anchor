"""Exercise OCR over the same Unix socket as an ordinary worker."""

import os
import signal
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

import httpx
import pytest
import uvicorn
from starlette.types import ASGIApp, Receive, Scope, Send

from rag_anchor.uploads import ocr_worker, pdf_ocr
from tests.integration.test_document_import import make_pdf

ENGINE_VERSION = "ocrmypdf/14.0.1+tesseract/5.3.0"


@contextmanager
def serve_ocr(app: ASGIApp) -> Generator[str]:
    with TemporaryDirectory(prefix="ra-ocr-", dir="/tmp") as folder:
        socket = str(Path(folder) / "server.sock")
        server = uvicorn.Server(
            uvicorn.Config(app, uds=socket, log_config=None, access_log=False)
        )
        thread = Thread(target=server.run, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while (
                not server.started and thread.is_alive() and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            assert server.started, "private OCR socket did not start"
            yield socket
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


def _ocr_app(command: tuple[str, ...], *, max_bytes: int = 1024 * 1024) -> ASGIApp:
    return ocr_worker.create_ocr_app(
        max_bytes=max_bytes,
        engine_version=ENGINE_VERSION,
        ocr_command=command,
        count_command=(sys.executable, "-c", "print(2)"),
    )


def test_ocr_socket_returns_pdf_and_rejects_invalid_page_ranges(tmp_path: Path) -> None:
    output = tmp_path / "result.pdf"
    expected = make_pdf("Native text", "Recognized B-120")
    output.write_bytes(expected)
    command = (
        sys.executable,
        "-c",
        "import shutil, sys; shutil.copyfile(sys.argv[1], sys.argv[-1])",
        str(output),
    )
    source = make_pdf("Native text", None, scanned=frozenset({2}))
    with serve_ocr(_ocr_app(command)) as socket:
        rendered = pdf_ocr.convert_pdf(
            socket, source, (2,), timeout_seconds=8, checkpoint=lambda: None
        )
        assert rendered.content == expected
        assert rendered.engine == ENGINE_VERSION
        with httpx.Client(transport=httpx.HTTPTransport(uds=socket)) as client:
            assert client.get("http://ocr/ready").status_code == 200
            for pages in ["2,2", "0", "3", "--force-ocr"]:
                error = client.post(
                    "http://ocr/ocr",
                    content=source,
                    headers={"Content-Type": "application/pdf", "X-OCR-Pages": pages},
                )
                assert error.status_code == 400


def test_cancelling_the_client_stops_the_ocr_process(tmp_path: Path) -> None:
    marker = tmp_path / "started"
    command = (
        sys.executable,
        "-c",
        "import os, sys, time; from pathlib import Path; "
        "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)",
        str(marker),
    )

    def checkpoint() -> None:
        if marker.exists():
            raise RuntimeError("cancel the import")

    source = make_pdf(None, None, scanned=frozenset({2}))
    with serve_ocr(_ocr_app(command)) as socket:
        with pytest.raises(RuntimeError, match="cancel the import"):
            pdf_ocr.convert_pdf(
                socket, source, (2,), timeout_seconds=8, checkpoint=checkpoint
            )
        pid = int(marker.read_text())
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.03)
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_ocr_output_over_the_cap_terminates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "oversize.pdf"
    output.write_bytes(b"%PDF-" + b"0" * 500)
    command = (
        sys.executable,
        "-c",
        "import shutil, sys; shutil.copyfile(sys.argv[1], sys.argv[-1])",
        str(output),
    )
    monkeypatch.setattr(ocr_worker, "MAX_SEARCHABLE_PDF_BYTES", 128)
    source = make_pdf(None, None, scanned=frozenset({2}))
    with serve_ocr(_ocr_app(command)) as socket:
        with pytest.raises(pdf_ocr.OcrError, match="ocr_output_too_large"):
            pdf_ocr.convert_pdf(
                socket, source, (2,), timeout_seconds=8, checkpoint=lambda: None
            )


def test_server_deadline_does_not_interrupt_process_cleanup_after_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "ocr-pid"
    command = (
        sys.executable,
        "-c",
        "import os, signal, sys, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)",
        str(marker),
    )
    monkeypatch.setattr(ocr_worker, "PDF_OCR_TIMEOUT_SECONDS", 2.0)
    source = make_pdf(None, None, scanned=frozenset({2}))
    try:
        with serve_ocr(_ocr_app(command)) as socket:
            with pytest.raises(pdf_ocr.OcrError, match="ocr_timeout"):
                pdf_ocr.convert_pdf(
                    socket, source, (2,), timeout_seconds=1.4, checkpoint=lambda: None
                )
            pid = int(marker.read_text())
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.03)
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
    finally:
        if marker.exists():
            with suppress(ProcessLookupError):
                os.kill(int(marker.read_text()), signal.SIGKILL)


def test_ocr_input_limit_is_distinct_from_the_output_limit() -> None:
    source = make_pdf(None, scanned=frozenset({1}))
    with serve_ocr(_ocr_app(("unused",), max_bytes=len(source) - 1)) as socket:
        with pytest.raises(pdf_ocr.OcrError, match="ocr_input_too_large"):
            pdf_ocr.convert_pdf(
                socket, source, (1,), timeout_seconds=8, checkpoint=lambda: None
            )


def test_truncated_ocr_response_is_terminal_after_valid_headers() -> None:
    async def disconnect_mid_body(_scope: Scope, _receive: Receive, send: Send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/pdf"),
                    (b"x-ocr-engine", ENGINE_VERSION.encode()),
                    (b"content-length", b"100"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b"%PDF-", "more_body": True})
        raise RuntimeError("synthetic truncated response")

    source = make_pdf(None, scanned=frozenset({1}))
    with serve_ocr(disconnect_mid_body) as socket:
        with pytest.raises(pdf_ocr.OcrError, match="ocr_failed"):
            pdf_ocr.convert_pdf(
                socket, source, (1,), timeout_seconds=8, checkpoint=lambda: None
            )
