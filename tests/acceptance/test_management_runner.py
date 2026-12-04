"""Public CLI behavior for isolated acceptance tooling."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/run_management_acceptance.py"


def test_plan_is_non_mutating_and_describes_only_owned_targets() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "plan", "--suite", "all"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout)
    assert set(plan["services"]) == {"postgres", "migrate", "api", "worker", "console"}
    assert plan["bind_address"] == "127.0.0.1"
    assert plan["development_target"] is False


def test_cleanup_of_a_finished_run_is_idempotent(tmp_path: Path) -> None:
    import shutil
    from uuid import uuid4

    script_dir = tmp_path / "scripts"
    script_dir.mkdir()
    script = script_dir / SCRIPT.name
    shutil.copy2(SCRIPT, script)
    run_id = "rag-anchor-acceptance-" + uuid4().hex[:12]
    run_dir = tmp_path / ".artifacts" / "management-acceptance" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "run_id": run_id,
                "owner_nonce": uuid4().hex,
                "cleaned": True,
                "stage": "finished",
            }
        )
    )
    (run_dir / "private").mkdir()
    (run_dir / "private/compose.env").write_text("placeholder=secret\n")
    result = subprocess.run(
        [sys.executable, str(script), "cleanup", "--run-id", run_id],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert not (run_dir / "private").exists()


def test_cleanup_removes_only_verified_owned_resources(tmp_path: Path) -> None:
    _cleanup_scenario(tmp_path, foreign=False)


def test_cleanup_rejects_a_foreign_owner_before_mutating(tmp_path: Path) -> None:
    _cleanup_scenario(tmp_path, foreign=True)


def _cleanup_scenario(tmp_path: Path, *, foreign: bool) -> None:
    import hashlib
    import os
    import shutil
    from uuid import uuid4

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / SCRIPT.name
    shutil.copy2(SCRIPT, script)
    run_id = "rag-anchor-acceptance-" + uuid4().hex[:12]
    nonce = uuid4().hex
    directory = tmp_path / ".artifacts" / "management-acceptance" / run_id
    (directory / "private").mkdir(parents=True)
    (directory / "private/compose.env").write_text("EXAMPLE=disposable\n")
    (directory / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "run_id": run_id,
                "owner_nonce": nonce,
                "cleaned": False,
                "daemon": hashlib.sha256(b"daemon-example").hexdigest(),
            }
        )
    )
    state = tmp_path / "docker-state.json"
    state.write_text(
        json.dumps(
            {
                "project": run_id,
                "nonce": uuid4().hex if foreign else nonce,
                "cleaned": False,
                "mutations": [],
            }
        )
    )
    binaries = tmp_path / "bin"
    binaries.mkdir()
    docker = binaries / "docker"
    docker.write_text(
        "#!"
        + sys.executable
        + "\n"
        + (Path(__file__).with_name("fixtures") / "tool_cleanup.py.txt").read_text()
    )
    docker.chmod(0o700)
    env = {
        **os.environ,
        "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
        "TOOL_DOCKER_STATE": str(state),
    }
    result = subprocess.run(
        [sys.executable, str(script), "cleanup", "--run-id", run_id],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    changes = json.loads(state.read_text())["mutations"]
    if foreign:
        assert result.returncode == 2
        assert changes == []
    else:
        assert result.returncode == 0, result.stderr
        assert len(changes) == 1
        assert "--volumes" in changes[0]
        assert changes[0][changes[0].index("-p") + 1] == run_id
        assert json.loads((directory / "manifest.json").read_text())["cleaned"] is True


@pytest.mark.parametrize(
    "arguments",
    [
        ["run", "--run-id", "../foreign"],
        ["cleanup", "--run-id", "rag-anchor-acceptance-000000000000"],
        ["run", "--suite", "live", "--case", "mixed"],
        ["run", "--database-url", "postgresql://example.invalid/foreign"],
        ["run", "--base-url", "http://127.0.0.1:8000"],
    ],
)
def test_external_or_invalid_targets_are_rejected_before_resources(
    arguments: list[str],
) -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *arguments],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2


@pytest.mark.parametrize("name", ["e2e_prepare_admin.py", "e2e_start_api.sh"])
def test_retired_entries_exit_without_reading_application_configuration(
    tmp_path: Path, name: str
) -> None:
    import os
    import shutil

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    copied = scripts / name
    shutil.copy2(ROOT / "scripts" / name, copied)
    marker = tmp_path / "configuration-was-sourced"
    (tmp_path / ".env").write_text("touch '" + str(marker) + "'\n")
    command = [sys.executable if name.endswith(".py") else "bash", str(copied)]
    env = {
        **os.environ,
        "RAG_ANCHOR_DATABASE_URL": "postgresql://unavailable@127.0.0.1:1/unavailable",
    }
    result = subprocess.run(
        command,
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 2
    assert "run_management_acceptance.py" in result.stderr
    assert not marker.exists()
