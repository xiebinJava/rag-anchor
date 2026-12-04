"""Exercise lifecycle failures through external command and HTTP boundaries."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def lifecycle(tmp_path: Path) -> Iterator[tuple[Path, dict[str, str], str, Path]]:
    class Console(BaseHTTPRequestHandler):
        def api_response(
            self, data: object, status: int = 200, *, envelope: bool = True
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            value = (
                {
                    "code": 10000 if status < 400 else 10409,
                    "msg": "controlled API response",
                    "trace_id": "acceptance-trace",
                    "data": data,
                }
                if envelope
                else data
            )
            self.wfile.write(json.dumps(value).encode())

        def state(self) -> dict[str, Any]:
            return json.loads((tmp_path / "external-state.json").read_text())

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            value = self.state()
            if self.path.endswith("/auth/bootstrap"):
                value["bootstrap_count"] = value.get("bootstrap_count", 0) + 1
                (tmp_path / "external-state.json").write_text(json.dumps(value))
                if value["mode"] == "bootstrap-conflict":
                    self.api_response(None, 409)
                else:
                    self.api_response(
                        {"token": uuid4().hex, "expires_at": "2099-01-01T00:00:00Z"}
                    )
            elif self.path.endswith("/reindex"):
                self.api_response({"id": "default-index-job"}, 202)
            elif self.path.endswith("/auth/logout"):
                self.api_response(None)
            elif self.path == "/api/v1/query":
                self.api_response({"no_answer": True, "answer": None, "citations": []})
            else:
                self.api_response(None, 404)

        def do_GET(self) -> None:
            if self.path == "/health":
                self.api_response({"status": "ok"}, envelope=False)
                return
            if self.path == "/ready":
                value = self.state()
                self.api_response(
                    {}, 200 if value.get("published") else 503, envelope=False
                )
                return
            if self.path.endswith("/ops/status"):
                value = self.state()
                directory = (
                    tmp_path / ".artifacts/management-acceptance" / value["run_id"]
                )
                manifest = json.loads((directory / "manifest.json").read_text())
                self.api_response(
                    {
                        "workers": [
                            {
                                "worker_id": "acceptance-worker-"
                                + manifest["owner_nonce"],
                                "stale": False,
                            }
                        ]
                    }
                )
                return
            if self.path.endswith("/jobs/default-index-job"):
                value = self.state()
                state = {
                    "job-failed": "failed",
                    "job-cancelled": "cancelled",
                    "job-unknown": "unknown",
                }.get(value["mode"], "succeeded")
                value["published"] = state == "succeeded"
                (tmp_path / "external-state.json").write_text(json.dumps(value))
                self.api_response({"status": state})
                return
            missing = "missing-acceptance.js" in self.path
            javascript = self.path.endswith(".js")
            self.send_response(404 if missing else 200)
            self.send_header(
                "Content-Type", "application/javascript" if javascript else "text/html"
            )
            self.send_header("Content-Security-Policy", "script-src 'self'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(
                b""
                if javascript
                else b'<script src="/console/static/entry.js"></script>'
            )

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Console)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    other = ThreadingHTTPServer(("127.0.0.1", 0), Console)
    other_thread = threading.Thread(target=other.serve_forever, daemon=True)
    other_thread.start()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("run_management_acceptance.py", "check_management_reports.py"):
        shutil.copy2(ROOT / "scripts" / name, scripts / name)
    (tmp_path / "frontend").mkdir()
    run_id = "rag-anchor-acceptance-" + uuid4().hex[:12]
    state = tmp_path / "external-state.json"
    state.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "port": server.server_port,
                "other_port": other.server_port,
                "active": False,
                "mode": "success",
                "mutations": [],
            }
        )
    )
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for suite in ("contract", "live"):
        shutil.copy2(
            Path(__file__).with_name("fixtures") / ("browser-" + suite + ".json"),
            binaries / ("browser-" + suite + ".json"),
        )
    external = (
        Path(__file__).with_name("fixtures") / "tool_lifecycle.py.txt"
    ).read_text()
    for name in ("docker", "npx", "uv", "node"):
        executable = binaries / name
        executable.write_text("#!" + sys.executable + "\n" + external)
        executable.chmod(0o700)
    env = {
        **os.environ,
        "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
        "TOOL_DOCKER_STATE": str(state),
    }
    try:
        yield scripts / "run_management_acceptance.py", env, run_id, state
    finally:
        other.shutdown()
        other.server_close()
        other_thread.join(timeout=2)
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def invoke(
    case: tuple[Path, dict[str, str], str, Path],
    mode: str = "success",
    suite: str = "contract",
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any], Path]:
    script, env, run_id, state = case
    value = json.loads(state.read_text())
    value["mode"] = mode
    state.write_text(json.dumps(value))
    result = subprocess.run(
        [sys.executable, str(script), "run", "--suite", suite, "--run-id", run_id],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    return (
        result,
        json.loads(state.read_text()),
        script.parent.parent / ".artifacts/management-acceptance" / run_id,
    )


def test_lifecycle_masks_authorization_and_runtime_secrets(
    lifecycle: tuple[Path, dict[str, str], str, Path],
) -> None:
    result, state, directory = invoke(lifecycle)
    assert result.returncode == 0, result.stderr
    assert state["active"] is False
    assert state["private_mode"] == "0o600"
    assert not (directory / "private").exists()
    exported = "".join(p.read_text() for p in (directory / "public").iterdir())
    assert state["secret"] not in exported
    assert "opaque-sensitive" not in exported
    assert "opaque-sensitive" not in result.stdout


@pytest.mark.parametrize(
    "mode,code", [("partial", 3), ("test-failure", 1), ("external", 2)]
)
def test_failure_codes_survive_owned_cleanup(
    lifecycle: tuple[Path, dict[str, str], str, Path], mode: str, code: int
) -> None:
    result, state, directory = invoke(lifecycle, mode)
    assert result.returncode == code, result.stderr
    assert state["active"] is False
    assert json.loads((directory / "manifest.json").read_text())["cleaned"] is True
    if mode == "external":
        assert state["mutations"] == []


def test_deadline_signal_preserves_failure_and_cleans_owned_resources(
    lifecycle: tuple[Path, dict[str, str], str, Path],
) -> None:
    import signal
    import time

    script, env, run_id, state_path = lifecycle
    value = json.loads(state_path.read_text())
    value["mode"] = "signal"
    state_path.write_text(json.dumps(value))
    process = subprocess.Popen(
        [sys.executable, str(script), "run", "--suite", "contract", "--run-id", run_id],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if json.loads(state_path.read_text()).get("ready_for_signal"):
                break
        except ValueError:
            pass
        time.sleep(0.01)
    else:
        process.kill()
        process.communicate()
        pytest.fail("External command did not start")
    process.send_signal(signal.SIGALRM)
    process.communicate(timeout=10)
    assert process.returncode == 3
    assert json.loads(state_path.read_text())["active"] is False


def test_published_port_must_match_the_owned_container_binding(
    lifecycle: tuple[Path, dict[str, str], str, Path],
) -> None:
    result, state, _directory = invoke(lifecycle, "wrong-port")
    assert result.returncode == 2
    assert state["active"] is False


@pytest.mark.parametrize(
    "mode,code",
    [
        ("bootstrap-conflict", 3),
        ("job-failed", 1),
        ("job-cancelled", 1),
        ("job-unknown", 3),
        ("success", 0),
    ],
)
def test_live_startup_rejects_existing_admins_and_waits_for_terminal_job_state(
    lifecycle: tuple[Path, dict[str, str], str, Path], mode: str, code: int
) -> None:
    result, state, _directory = invoke(lifecycle, mode, suite="live")
    assert result.returncode == code, result.stderr
    assert state["active"] is False
    if code:
        assert "private_mode" not in state
    else:
        assert state["published"] is True


def test_unredactable_artifacts_are_never_published(
    lifecycle: tuple[Path, dict[str, str], str, Path],
) -> None:
    result, state, directory = invoke(lifecycle, "unredactable")
    assert result.returncode == 4
    assert state["active"] is False
    assert not (directory / "public").exists()
    assert not (directory / "export").exists()


def test_modern_compose_plugin_is_accepted(
    lifecycle: tuple[Path, dict[str, str], str, Path],
) -> None:
    result, state, _directory = invoke(lifecycle, "new-compose")
    assert result.returncode == 0, result.stderr
    assert state["active"] is False


def test_interrupt_stops_owned_descendant_before_finalization(
    lifecycle: tuple[Path, dict[str, str], str, Path],
) -> None:
    import signal
    import time

    script, env, run_id, state_path = lifecycle
    value = json.loads(state_path.read_text())
    value["mode"] = "descendant"
    state_path.write_text(json.dumps(value))
    process = subprocess.Popen(
        [sys.executable, str(script), "run", "--suite", "contract", "--run-id", run_id],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    child_pid = None
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                state = json.loads(state_path.read_text())
                if state.get("ready_for_signal"):
                    child_pid = state["descendant_pid"]
                    break
            except ValueError:
                pass
            time.sleep(0.01)
        else:
            pytest.fail("Owned descendant did not start")
        process.send_signal(signal.SIGTERM)
        process.communicate(timeout=12)
        assert process.returncode == 3
        heartbeat = state_path.parent / "descendant-heartbeat"
        before = heartbeat.read_text()
        time.sleep(0.06)
        assert heartbeat.read_text() == before, (
            "Descendant continued after resource finalization"
        )
        assert json.loads(state_path.read_text())["active"] is False
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
        if child_pid:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize("collision", ["resources", "image-tag"])
def test_existing_docker_identities_are_rejected_before_mutation(
    lifecycle: tuple[Path, dict[str, str], str, Path], collision: str
) -> None:
    _script, _env, _run_id, state_path = lifecycle
    value = json.loads(state_path.read_text())
    value["active"] = collision == "resources"
    value["image_created"] = collision == "image-tag"
    state_path.write_text(json.dumps(value))
    result, state, directory = invoke(lifecycle)
    assert result.returncode == 2
    assert state["mutations"] == [], "Existing Docker identity was mutated"
    assert state["active"] == (collision == "resources")
    assert not directory.exists()


@pytest.mark.parametrize(
    "mode,code", [("contract-failure", 1), ("contract-report-failure", 4)]
)
def test_all_stops_before_live_initialization_after_first_suite_failure(
    lifecycle: tuple[Path, dict[str, str], str, Path], mode: str, code: int
) -> None:
    result, state, _directory = invoke(lifecycle, mode, suite="all")
    assert result.returncode == code
    assert state["browser_suites"] == ["contract"]
    assert state.get("bootstrap_count", 0) == 0
    assert state["active"] is False
