"""Check the Compose surfaces used by operators and deployment acceptance."""

import hashlib
import json
import os
import runpy
import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_release_compose_publishes_only_the_console() -> None:
    if not shutil.which("docker"):
        pytest.skip("Docker Compose is required to render the deployment config")

    compose = [
        "docker",
        "compose",
        "--env-file",
        ".env.example",
        "-p",
        "rag-anchor-topology-test",
        "-f",
        "docker-compose.yml",
    ]
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("RAG_ANCHOR_", "COMPOSE_"))
    }

    def config(*overlays: str) -> dict[str, Any]:
        rendered = subprocess.run(
            [*compose, *overlays, "config", "--format", "json"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        return cast(dict[str, Any], json.loads(rendered.stdout))

    release = config()
    services = release["services"]
    assert set(services) == {"postgres", "migrate", "api", "worker", "console"}
    assert all(not service.get("container_name") for service in services.values())
    assert {name for name, spec in services.items() if spec.get("ports")} == {"console"}
    (console_port,) = services["console"]["ports"]
    assert (
        console_port["host_ip"],
        console_port["published"],
        console_port["target"],
    ) == (
        "127.0.0.1",
        "8080",
        80,
    )
    assert services["console"]["depends_on"]["api"]["condition"] == "service_healthy"
    assert (
        services["migrate"]["depends_on"]["postgres"]["condition"] == "service_healthy"
    )
    app = services["migrate"]
    assert app["image"] == "rag-anchor-topology-test-app:local"
    for name in ("api", "worker"):
        service = services[name]
        assert service["image"] == app["image"]
        assert service["pull_policy"] == "never"
        assert (
            service["depends_on"]["migrate"]["condition"]
            == "service_completed_successfully"
        )
        assert (
            service["environment"]["RAG_ANCHOR_DATABASE_URL"]
            == app["environment"]["RAG_ANCHOR_DATABASE_URL"]
        )
    assert release["volumes"]["rag_anchor_pgdata"]["name"] == (
        "rag-anchor-topology-test_rag_anchor_pgdata"
    )
    rollback = config("-f", "docker-compose.legacy-rollback.yml")["services"]
    assert [name for name, spec in rollback.items() if spec.get("ports")] == ["console"]
    assert rollback["console"]["volumes"][0]["target"] == (
        "/etc/nginx/rag-anchor-rollback/legacy.conf"
    )
    assert rollback["console"]["volumes"][0]["read_only"] is True
    dev = config("-f", "docker-compose.dev.yml")["services"]
    for name, target in (("api", 8000), ("postgres", 5432)):
        (port,) = dev[name]["ports"]
        assert (port["host_ip"], port["published"], port["target"]) == (
            "127.0.0.1",
            str(target),
            target,
        )


@pytest.fixture
def runner_namespace() -> dict[str, Any]:
    runner = runpy.run_path(str(ROOT / "scripts/run_management_acceptance.py"))
    return cast(dict[str, Any], runner["deployment_restart"].__globals__)


@pytest.mark.parametrize(
    ("gateway_message", "trace_id"),
    [
        ("request body exceeds max size of 11534336 bytes", "a" * 32),
        ("request body exceeds gateway max size", ""),
    ],
)
def test_evaluation_upload_gate_requires_gateway_proof(
    runner_namespace: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    gateway_message: str,
    trace_id: str,
) -> None:
    requests = 0

    def reject(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        gateway = requests % 2 == 0
        return httpx.Response(
            413,
            json={
                "code": 40001,
                "msg": "request validation failed",
                "trace_id": trace_id if gateway else "a" * 32,
                "data": {
                    "errors": [
                        {
                            "loc": ["body"] if gateway else ["body", "file"],
                            "msg": gateway_message if gateway else "file too large",
                            "type": "value_error",
                        }
                    ]
                },
            },
        )

    client = httpx.Client(
        base_url="http://127.0.0.1:8080", transport=httpx.MockTransport(reject)
    )

    def local_client(**_kwargs: object) -> httpx.Client:
        return client

    def login(*_args: object) -> str:
        return "test-token"

    monkeypatch.setattr(httpx, "Client", local_client)
    monkeypatch.setitem(runner_namespace, "deployment_login", login)

    with pytest.raises(RuntimeError, match="expected layer"):
        runner_namespace["verify_evaluation_upload_limits"](
            "http://127.0.0.1:8080",
            "fixture-user",
            "fixture-password",
            [],
            10 * 1024 * 1024,
        )
    assert requests == 2


def test_restart_refuses_to_replace_a_lost_database_volume(
    runner_namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    volumes = iter([("owned", "original"), ("owned", "replacement")])
    api_ids = iter(["original-api", "new-api"])
    commands: list[list[str]] = []

    def container(_manifest: object, service: str) -> dict[str, str]:
        return {"Id": next(api_ids) if service == "api" else "same-console"}

    def compose(_manifest: object, command: list[str], **_kwargs: object) -> None:
        commands.append(command)

    def volume(_manifest: object) -> tuple[str, str]:
        return next(volumes)

    def healthy(_client: object) -> None:
        return None

    monkeypatch.setitem(runner_namespace, "deployment_volume", volume)
    monkeypatch.setitem(runner_namespace, "deployment_container", container)
    monkeypatch.setitem(runner_namespace, "compose", compose)
    monkeypatch.setitem(runner_namespace, "wait_for_api", healthy)

    with pytest.raises(RuntimeError, match="changed the deployment database volume"):
        runner_namespace["deployment_restart"]({}, "http://127.0.0.1:8080")
    assert commands[-1] == ["down"]
    assert len(commands) == 2


@pytest.mark.parametrize(
    ("failure", "message", "expected_calls"),
    [
        ("same", "owned, separate project", []),
        ("nonempty", "database is not empty", ["psql"]),
        ("checksum", "checksum mismatch", ["psql"]),
        ("failed", "PostgreSQL restore failed", ["psql", "pg_restore"]),
    ],
)
def test_restore_checks_target_before_import(
    runner_namespace: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure: str,
    message: str,
    expected_calls: list[str],
) -> None:
    source = {"run_id": "source", "daemon": "local"}
    target = {
        "run_id": "source" if failure == "same" else "target",
        "daemon": "local",
        "restore_parent": "source",
    }
    archive = tmp_path / "fixture.dump"
    archive.write_bytes(b"synthetic archive")
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    calls: list[str] = []

    def volume(project: dict[str, str]) -> tuple[str, str]:
        return project["run_id"] + "-volume", "timestamp"

    def container(project: dict[str, str], _service: str) -> dict[str, object]:
        return {
            "Id": project["run_id"] + "-container",
            "Mounts": [
                {
                    "Type": "volume",
                    "Name": volume(project)[0],
                    "Destination": "/var/lib/postgresql/data",
                }
            ],
        }

    def resources(_project: object) -> dict[str, list[str]]:
        return {"container": ["target-container"]}

    def database(
        _project: object, command: list[str], **_options: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(command[0])
        return subprocess.CompletedProcess(
            command,
            int(command[0] == "pg_restore"),
            "1" if failure == "nonempty" else "0",
            "",
        )

    monkeypatch.setitem(runner_namespace, "daemon_identity", lambda: "local")
    monkeypatch.setitem(runner_namespace, "deployment_volume", volume)
    monkeypatch.setitem(runner_namespace, "deployment_container", container)
    monkeypatch.setitem(runner_namespace, "resources", resources)
    monkeypatch.setitem(runner_namespace, "database_command", database)

    with pytest.raises(RuntimeError, match=message):
        runner_namespace["restore_deployment_backup"](
            source, target, archive, "wrong" if failure == "checksum" else checksum
        )
    assert calls == expected_calls


@pytest.mark.parametrize("count", ["1", "2"])
def test_legacy_rollback_rejects_unfinished_jobs_even_after_shutdown(
    runner_namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch, count: str
) -> None:
    check = runner_namespace["verify_cold_rollback_queue"]

    def database_command(
        _manifest: object, args: list[str]
    ) -> subprocess.CompletedProcess[str]:
        assert "status IN ('pending', 'running')" in args[-1]
        assert "run_after" not in args[-1]
        return subprocess.CompletedProcess(args, 0, stdout=count + "\n")

    monkeypatch.setitem(check.__globals__, "database_command", database_command)
    with pytest.raises(
        runner_namespace["AcceptanceError"], match="pending and running"
    ):
        check({"run_id": "fixture"})
