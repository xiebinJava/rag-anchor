#!/usr/bin/env python3
"""Run management acceptance in an owned, disposable Compose project."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryFile
from typing import Any, BinaryIO, cast

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / ".artifacts" / "management-acceptance"
SUITES = ("backend", "contract", "live", "all", "deployment")
CASES = (
    "nondefault",
    "changed-default",
    "mixed",
    "stable",
    "failure",
    "legacy",
    "regression",
)
RUN_LABEL = "io.rag-anchor.acceptance.run"
OWNER_LABEL = "io.rag-anchor.acceptance.nonce"
SERVICES = {"postgres", "migrate", "api", "worker", "console"}
GATEWAY_BODY_LIMIT_MESSAGE = "request body exceeds gateway max size"
MULTIPART_OVERHEAD_BYTES = 1024 * 1024
# Last available repository snapshot predating PDF OCR.
PDF_OCR_ROLLBACK_REF = "d4c9515ce1a7198a8db59aa32c20ddd2e235a70c"
Json = dict[str, Any]


class AcceptanceError(RuntimeError):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def run_path(run_id: str) -> Path:
    if not re.fullmatch(r"rag-anchor-acceptance-[a-f0-9]{12,32}", run_id):
        raise AcceptanceError(2, "Invalid acceptance run ID")
    path = OUTPUT / run_id
    if not path.resolve().is_relative_to(ROOT):
        raise AcceptanceError(2, "Acceptance path leaves the repository")
    return path


def deployment_evaluation(manifest: Json) -> bool:
    enabled = manifest.get("with_evaluation", False)
    if type(enabled) is not bool or (enabled and manifest.get("suite") != "deployment"):
        raise AcceptanceError(2, "Invalid evaluation acceptance mode")
    return enabled


def deployment_pdf_ocr(manifest: Json) -> bool:
    enabled = manifest.get("with_pdf_ocr", False)
    if type(enabled) is not bool or (enabled and manifest.get("suite") != "deployment"):
        raise AcceptanceError(2, "--with-pdf-ocr requires the deployment suite")
    return enabled


def deployment_upload_limit(manifest: Json) -> int:
    return (15 if deployment_pdf_ocr(manifest) else 10) * 1024 * 1024


def expected_services(manifest: Json) -> set[str]:
    services = set(SERVICES)
    if deployment_evaluation(manifest):
        services.add("evaluation-worker")
    if deployment_pdf_ocr(manifest):
        services.add("pdf-ocr")
    return services


def read_manifest(run_id: str) -> Json:
    try:
        data = json.loads((run_path(run_id) / "manifest.json").read_text())
    except (OSError, ValueError) as exc:
        raise AcceptanceError(2, "Missing or invalid owned run manifest") from exc
    if not isinstance(data, dict):
        raise AcceptanceError(2, "Invalid run manifest")
    manifest = cast(Json, data)
    if (
        manifest.get("version") != 1
        or manifest.get("run_id") != run_id
        or not re.fullmatch(r"[a-f0-9]{32}", str(manifest.get("owner_nonce", "")))
    ):
        raise AcceptanceError(2, "Run manifest identity mismatch")
    deployment_evaluation(manifest)
    deployment_pdf_ocr(manifest)
    return manifest


def write_json(path: Path, data: Json) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    temporary.chmod(0o600)
    temporary.replace(path)


def clean_environment() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("RAG_ANCHOR_", "ACCEPTANCE_", "E2E_", "COMPOSE_"))
        and key != "API_PROXY_TARGET"
    }


def stop_command(process: subprocess.Popen[str]) -> None:
    previous = {
        sig: signal.signal(sig, signal.SIG_IGN)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGALRM)
    }
    try:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            process.poll()
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate(timeout=2)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def run_command(
    command: list[str],
    *,
    cwd: Path = ROOT,
    env: dict[str, str],
    timeout: float,
    source: BinaryIO | None = None,
    destination: BinaryIO | None = None,
) -> subprocess.CompletedProcess[str]:
    with subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=source,
        stdout=subprocess.PIPE if destination is None else destination,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            stop_command(process)
            raise
        return subprocess.CompletedProcess(
            command, process.returncode, stdout or "", stderr
        )


def docker(
    args: list[str],
    *,
    timeout: float = 90,
    check: bool = True,
    source: BinaryIO | None = None,
    destination: BinaryIO | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        result = run_command(
            ["docker", *args],
            cwd=ROOT,
            env=clean_environment(),
            timeout=timeout,
            source=source,
            destination=destination,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AcceptanceError(3, "Docker command unavailable or timed out") from exc
    if check and result.returncode:
        raise AcceptanceError(3, "Docker operation failed: " + " ".join(args[:2]))
    return result


def daemon_identity() -> str:
    value = docker(["info", "--format", "{{.ID}}"]).stdout.strip()
    if not value:
        raise AcceptanceError(3, "Docker daemon identity unavailable")
    return hashlib.sha256(value.encode()).hexdigest()


def compose(
    manifest: Json, args: list[str], **kwargs: Any
) -> subprocess.CompletedProcess[str]:
    run_id = str(manifest["run_id"])
    files = (
        ("docker-compose.yml", "docker-compose.deployment-acceptance.yml")
        if manifest.get("suite") == "deployment"
        else ("docker-compose.acceptance.yml",)
    )
    if deployment_pdf_ocr(manifest):
        files += ("docker-compose.pdf-ocr.yml", "docker-compose.pdf-ocr-acceptance.yml")
    if manifest.get("legacy_rollback") is True:
        files += ("docker-compose.legacy-rollback.yml",)
    return docker(
        [
            "compose",
            *(["--profile", "evaluation"] if deployment_evaluation(manifest) else []),
            "--env-file",
            str(run_path(run_id) / "private/compose.env"),
            "-p",
            run_id,
            *(part for name in files for part in ("-f", str(ROOT / name))),
            *args,
        ],
        **kwargs,
    )


def resources(manifest: Json) -> dict[str, list[str]]:
    selector = "label=com.docker.compose.project=" + str(manifest["run_id"])
    return {
        "container": docker(["ps", "-aq", "--filter", selector]).stdout.split(),
        "network": docker(["network", "ls", "-q", "--filter", selector]).stdout.split(),
        "volume": docker(["volume", "ls", "-q", "--filter", selector]).stdout.split(),
    }


def ensure_unused(run_id: str) -> None:
    if any(resources({"run_id": run_id}).values()):
        raise AcceptanceError(2, "Run ID already has Docker resources; refusing reuse")
    for kind in ("app", "console", "pdf-ocr", "rollback"):
        result = docker(
            ["image", "inspect", f"rag-anchor-acceptance-{kind}:{run_id}"], check=False
        )
        if result.returncode == 0:
            raise AcceptanceError(2, "Run image tag already exists; refusing reuse")
        if "No such" not in result.stderr:
            raise AcceptanceError(3, "Could not verify run image tag availability")


def check_resources(manifest: Json, found: dict[str, list[str]]) -> None:
    for kind, identifiers in found.items():
        if not identifiers:
            continue
        args = (
            ["inspect", *identifiers]
            if kind == "container"
            else [kind, "inspect", *identifiers]
        )
        try:
            raw: object = json.loads(docker(args).stdout)
            if not isinstance(raw, list):
                raise ValueError("not a resource list")
            rows = cast(list[Json], raw)
        except ValueError as exc:
            raise AcceptanceError(2, "Invalid Docker resource metadata") from exc
        if len(rows) != len(identifiers):
            raise AcceptanceError(2, "Docker resource metadata incomplete")
        for row in rows:
            labels = (
                row.get("Config", {}).get("Labels", {})
                if kind == "container"
                else row.get("Labels", {})
            )
            if not isinstance(labels, dict):
                raise AcceptanceError(2, "Invalid resource labels")
            labels = cast(Json, labels)
            if (
                labels.get(RUN_LABEL) != manifest["run_id"]
                or labels.get(OWNER_LABEL) != manifest["owner_nonce"]
                or labels.get("com.docker.compose.project") != manifest["run_id"]
            ):
                raise AcceptanceError(2, "Resource ownership mismatch; cleanup refused")
            if kind == "container" and labels.get(
                "com.docker.compose.service"
            ) not in expected_services(manifest):
                raise AcceptanceError(2, "Unexpected service in acceptance project")


def remove_private(run_id: str) -> None:
    private = run_path(run_id) / "private"
    if private.is_symlink():
        raise AcceptanceError(2, "Private run directory is a symbolic link")
    try:
        if private.exists():
            shutil.rmtree(private)
    except OSError:
        raise AcceptanceError(5, "Private artifact removal failed") from None


def cleanup(run_id: str) -> None:
    manifest = read_manifest(run_id)
    if manifest.get("cleaned") is True:
        remove_private(run_id)
        return
    if manifest.get("daemon") != daemon_identity():
        raise AcceptanceError(2, "Docker daemon changed; cleanup refused")
    child_id = manifest.get("restore_run_id")
    if child_id is not None:
        child = read_manifest(str(child_id))
        if (
            child_id == run_id
            or manifest.get("suite") != "deployment"
            or manifest.get("restore_parent") is not None
            or child.get("suite") != "deployment"
            or child.get("restore_parent") != run_id
            or child.get("daemon") != manifest["daemon"]
        ):
            raise AcceptanceError(
                2, "Restore project relationship mismatch; cleanup refused"
            )
        cleanup(str(child_id))
    found = resources(manifest)
    check_resources(manifest, found)
    if any(found.values()):
        env_file = run_path(run_id) / "private/compose.env"
        if not env_file.is_file():
            raise AcceptanceError(2, "Private Compose environment missing")
        compose(manifest, ["down", "--volumes"], timeout=90)
        if any(resources(manifest).values()):
            raise AcceptanceError(5, "Owned resources remain after cleanup")
    for tag in manifest.get("images", []):
        if tag not in {
            f"rag-anchor-acceptance-app:{run_id}",
            f"rag-anchor-acceptance-console:{run_id}",
            f"rag-anchor-acceptance-pdf-ocr:{run_id}",
            f"rag-anchor-acceptance-rollback:{run_id}",
        }:
            raise AcceptanceError(2, "Unowned image tag in manifest")
        image = docker(["image", "inspect", str(tag)], check=False)
        if image.returncode:
            if "No such" in image.stderr:
                continue
            raise AcceptanceError(5, "Cannot inspect owned image")
        labels = json.loads(image.stdout)[0].get("Config", {}).get("Labels", {})
        if (
            labels.get(RUN_LABEL) != run_id
            or labels.get(OWNER_LABEL) != manifest["owner_nonce"]
        ):
            raise AcceptanceError(2, "Image ownership mismatch; cleanup refused")
        docker(["image", "rm", str(tag)])
    remove_private(run_id)
    manifest["cleaned"] = True
    write_json(run_path(run_id) / "manifest.json", manifest)


def redact(text: str, secrets_to_hide: list[str]) -> str:
    for secret in sorted(secrets_to_hide, key=len, reverse=True):
        if secret:
            text = text.replace(secret, "[REDACTED]")
    text = re.sub(
        r"(?im)(authorization[\"']?\s*[:=]\s*[\"']?)[^\r\n\"',}]+",
        r"\1[REDACTED]",
        text,
    )
    text = re.sub(r"(?i)Bearer\s+[^\s\"'<>]+", "Bearer [REDACTED]", text)
    return re.sub(
        r'(?i)(["\x27]?(?:access_token|token|password|secret)["\x27]?\s*[:=]\s*["\x27]?)[^\s"\x27,}]+',
        r"\1[REDACTED]",
        text,
    )


def fixed_app_environment(database_url: str) -> dict[str, str]:
    return {
        "RAG_ANCHOR_DATABASE_URL": database_url,
        "RAG_ANCHOR_DEFAULT_KNOWLEDGE_BASE_ID": "default",
        "RAG_ANCHOR_EMBEDDING_PROVIDER": "fake",
        "RAG_ANCHOR_EMBEDDING_MODEL_KEY": "fake-hash-v1",
        "RAG_ANCHOR_EMBEDDING_VERSION": "fake-v1",
        "RAG_ANCHOR_EMBEDDING_DIMENSIONS": "8",
        "RAG_ANCHOR_ANSWER_PROVIDER": "fake",
        "RAG_ANCHOR_ANSWER_MODEL_KEY": "fake-answer",
        "RAG_ANCHOR_ANSWER_VERSION": "fake-answer-v1",
        "RAG_ANCHOR_CHUNK_SIZE": "512",
        "RAG_ANCHOR_CHUNK_OVERLAP": "64",
        "RAG_ANCHOR_CHUNK_MIN_SIZE": "80",
        "RAG_ANCHOR_CHUNK_MAX_SIZE": "800",
        "RAG_ANCHOR_JOBS_SYNC": "",
        "RAG_ANCHOR_DOCUMENT_IMPORTS_ENABLED": "1",
        "RAG_ANCHOR_QUERY_RATE_LIMIT_PER_MINUTE": "0",
        "RAG_ANCHOR_READY_CHECK_TTL_SECONDS": "0",
    }


def wait_until(predicate: Callable[[], bool], seconds: float, description: str) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AcceptanceError(3, description + " timed out")


def published_port(manifest: Json, service: str, target: int) -> int:
    value = compose(manifest, ["port", service, str(target)]).stdout.strip()
    match = re.fullmatch(r"127\.0\.0\.1:(\d+)", value)
    if not match or not 0 < int(match[1]) < 65536:
        raise AcceptanceError(2, "Published port is not an owned loopback binding")
    check_resources(manifest, resources(manifest))
    identifiers = compose(manifest, ["ps", "-q", service]).stdout.split()
    if len(identifiers) != 1:
        raise AcceptanceError(2, "Acceptance service has no unique running container")
    rows: list[Json] = json.loads(docker(["inspect", identifiers[0]]).stdout)
    if len(rows) != 1:
        raise AcceptanceError(2, "Container binding metadata unavailable")
    row = rows[0]
    labels: Json = row.get("Config", {}).get("Labels", {})
    bindings = row.get("NetworkSettings", {}).get("Ports", {}).get(str(target) + "/tcp")
    if (
        labels.get(RUN_LABEL) != manifest["run_id"]
        or labels.get(OWNER_LABEL) != manifest["owner_nonce"]
        or labels.get("com.docker.compose.service") != service
        or row.get("State", {}).get("Running") is not True
        or bindings != [{"HostIp": "127.0.0.1", "HostPort": match[1]}]
    ):
        raise AcceptanceError(2, "Published address does not match the owned container")
    manifest.setdefault("endpoints", {})[service] = {
        "container_id": identifiers[0],
        "port": int(match[1]),
    }
    write_json(run_path(str(manifest["run_id"])) / "manifest.json", manifest)
    return int(match[1])


def validate_topology(manifest: Json) -> None:
    value = json.loads(compose(manifest, ["config", "--format", "json"]).stdout)
    services = expected_services(manifest)
    if set(value.get("services", {})) != services:
        raise AcceptanceError(2, "Unexpected acceptance services")
    if manifest.get("suite") == "deployment":
        exposed = {name for name in services if value["services"][name].get("ports")}
        if exposed != {"console"} or len(value["services"]["console"]["ports"]) != 1:
            raise AcceptanceError(2, "Deployment must publish only the console")
    if deployment_pdf_ocr(manifest):
        ocr = value["services"]["pdf-ocr"]
        if (
            ocr.get("network_mode") != "none"
            or ocr.get("read_only") is not True
            or set(ocr["environment"])
            != {"RAG_ANCHOR_PDF_OCR_SOCKET", "RAG_ANCHOR_PREVIEW_MAX_BYTES"}
        ):
            raise AcceptanceError(2, "OCR acceptance requires an isolated PDF worker")
    for service in value["services"].values():
        labels = service.get("labels", {})
        if (
            labels.get(RUN_LABEL) != manifest["run_id"]
            or labels.get(OWNER_LABEL) != manifest["owner_nonce"]
        ):
            raise AcceptanceError(2, "Missing service ownership labels")
        if service.get("container_name"):
            raise AcceptanceError(2, "Fixed container names are forbidden")
        if any(volume.get("type") != "volume" for volume in service.get("volumes", [])):
            raise AcceptanceError(2, "Host binds are forbidden")
        if any(
            str(port.get("published")) != "0" or port.get("host_ip") != "127.0.0.1"
            for port in service.get("ports", [])
        ):
            raise AcceptanceError(2, "Fixed or public ports are forbidden")
    for kind in ("networks", "volumes"):
        for resource in value.get(kind, {}).values():
            labels = resource.get("labels", {})
            if resource.get("external") or not str(resource.get("name", "")).startswith(
                str(manifest["run_id"]) + "_"
            ):
                raise AcceptanceError(2, "External or shared resources are forbidden")
            if (
                labels.get(RUN_LABEL) != manifest["run_id"]
                or labels.get(OWNER_LABEL) != manifest["owner_nonce"]
            ):
                raise AcceptanceError(2, "Missing resource ownership labels")
    participants = expected_services(manifest) - {
        "postgres",
        "migrate",
        "console",
        "pdf-ocr",
    }
    for role in sorted(participants):
        env = value["services"][role]["environment"]
        if (
            env.get("RAG_ANCHOR_JOBS_SYNC")
            or env.get("RAG_ANCHOR_EMBEDDING_PROVIDER") != "fake"
            or env.get("RAG_ANCHOR_ANSWER_PROVIDER", "fake") != "fake"
        ):
            raise AcceptanceError(
                2, "Acceptance requires Fake providers and independent workers"
            )


def run_logged(
    manifest: Json,
    command: list[str],
    env: dict[str, str],
    name: str,
    timeout: float,
    *,
    cwd: Path = ROOT,
) -> int:
    directory = run_path(str(manifest["run_id"])) / "private"
    try:
        result = run_command(
            command,
            cwd=cwd,
            env=env,
            timeout=timeout,
        )
        (directory / (name + ".log")).write_text(result.stdout + result.stderr)
        return result.returncode
    except subprocess.TimeoutExpired as exc:
        raise AcceptanceError(3, name + " timed out") from exc


def prepare_services(manifest: Json, services: list[str]) -> None:
    directory = run_path(str(manifest["run_id"]))
    builds = (["migrate"] if "postgres" in services else []) + (
        ["console"] if "console" in services else []
    )
    manifest["images"] = [
        (
            "rag-anchor-acceptance-app:"
            if role == "migrate"
            else "rag-anchor-acceptance-console:"
        )
        + str(manifest["run_id"])
        for role in builds
    ]
    write_json(directory / "manifest.json", manifest)
    for role in builds:
        result = compose(manifest, ["build", role], timeout=900, check=False)
        (directory / "private" / ("build-" + role + ".log")).write_text(
            result.stdout + result.stderr
        )
        if result.returncode:
            raise AcceptanceError(3, "Acceptance image build failed: " + role)
    if "postgres" in services:
        compose(manifest, ["up", "-d", "--no-deps", "postgres"])

        def postgres_ready() -> bool:
            ids = compose(manifest, ["ps", "-q", "postgres"]).stdout.strip()
            if not ids:
                return False
            row = json.loads(docker(["inspect", ids]).stdout)[0]
            return row.get("State", {}).get("Health", {}).get("Status") == "healthy"

        wait_until(postgres_ready, 180, "PostgreSQL readiness")
        result = compose(
            manifest, ["run", "--rm", "--no-deps", "migrate"], timeout=180, check=False
        )
        (directory / "private/migrate.log").write_text(result.stdout + result.stderr)
        if result.returncode:
            raise AcceptanceError(3, "Database migration failed")
    remaining = [role for role in ("api", "worker", "console") if role in services]
    if remaining:
        compose(manifest, ["up", "-d", "--no-deps", *remaining])


def collect_service_logs(manifest: Json) -> None:
    found = resources(manifest)
    check_resources(manifest, found)
    if not found["container"]:
        return
    result = compose(
        manifest,
        ["logs", "--no-color", "--timestamps", "api", "worker", "console"],
        timeout=10,
        check=False,
    )
    if result.returncode:
        raise AcceptanceError(3, "Service log collection failed")
    path = run_path(str(manifest["run_id"])) / "private/services.log"
    path.write_text(result.stdout + result.stderr)


def public_summary(directory: Path, manifest: Json) -> None:
    summary = {
        key: manifest.get(key)
        for key in (
            "version",
            "run_id",
            "suite",
            "case",
            "stage",
            "result",
            "code",
            "cleaned",
            "cleanup_error",
            "artifact_error",
            "worker_verified",
            "default_index_verified",
        )
    }
    if manifest.get("suite") == "deployment":
        for key in (
            "git_sha",
            "worktree_dirty",
            "compose_version",
            "image_ids",
            "stages",
            "failed_stage",
            "with_evaluation",
            "evaluation_browser",
            "with_pdf_ocr",
            "pdf_ocr_checks",
            "pdf_ocr_rollback",
            "services",
        ):
            if key in manifest:
                summary[key] = manifest[key]
    write_json(directory / "summary.json", summary)
    links = "".join(
        '<li><a href="'
        + html.escape(path.name, quote=True)
        + '">'
        + html.escape(path.name)
        + "</a></li>"
        for path in sorted(directory.iterdir())
        if path.is_file() and path.name != "index.html"
    )
    (directory / "index.html").write_text(
        "<!doctype html><meta charset='utf-8'><title>Management acceptance</title>"
        "<h1>Management acceptance</h1><pre>"
        + html.escape(json.dumps(summary, indent=2))
        + "</pre><ul>"
        + links
        + "</ul>"
    )


def export_reports(manifest: Json, secrets_to_hide: list[str]) -> None:
    directory = run_path(str(manifest["run_id"]))
    private = directory / "private"
    if manifest.get("suite") == "deployment":
        public = directory / "public"
        public.mkdir(mode=0o700)
        public_summary(public, manifest)
        return
    staging = directory / "export"
    staging.mkdir(mode=0o700)
    try:
        for path in private.iterdir():
            if path.suffix not in {".json", ".xml", ".log"}:
                continue
            if path.is_symlink():
                raise AcceptanceError(4, "Artifact symbolic links are forbidden")
            content = redact(path.read_text(errors="replace"), secrets_to_hide)
            unsafe = re.search(
                r"-----BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY-----"
                r"|\bsk-(?:live|proj)-[A-Za-z0-9]{16,}",
                content,
            )
            if unsafe or any(
                secret and secret in content for secret in secrets_to_hide
            ):
                raise AcceptanceError(4, "Artifact secret scan failed")
            (staging / path.name).write_text(content)
        for path in (private / "browser-results").rglob("*.png"):
            if path.is_symlink() or not path.resolve().is_relative_to(
                private.resolve()
            ):
                raise AcceptanceError(4, "Invalid screenshot path")
            data = path.read_bytes()
            if (
                not data.startswith(b"\x89PNG\r\n\x1a\n")
                or len(data) > 12 * 1024 * 1024
            ):
                raise AcceptanceError(4, "Invalid screenshot artifact")
            output = (
                staging / "screenshots" / path.relative_to(private / "browser-results")
            )
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(data)
        public_summary(staging, manifest)
        public = directory / "public"
        if public.exists():
            raise AcceptanceError(4, "Public report already exists")
        staging.replace(public)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise AcceptanceError(4, "Artifact export rejected") from None


def preflight(suite: str) -> None:
    required = ["docker", "uv"] + (["node", "npm", "npx"] if suite != "backend" else [])
    if any(shutil.which(binary) is None for binary in required):
        raise AcceptanceError(
            3, "Acceptance tools unavailable; install the documented prerequisites"
        )
    version = docker(["compose", "version", "--short"]).stdout.strip().removeprefix("v")
    compose_version = re.fullmatch(r"(\d+)\.\d+\.\d+(?:[-+].*)?", version)
    if not compose_version or int(compose_version[1]) < 2:
        raise AcceptanceError(3, "Docker Compose v2 or newer is required")
    if suite == "backend":
        return
    try:
        node = run_command(
            ["node", "--version"],
            env=clean_environment(),
            timeout=10,
        )
        match = re.fullmatch(r"v(\d+)\.(\d+)\.\d+\s*", node.stdout)
        if (
            node.returncode
            or not match
            or not (int(match[1]) >= 24 or int(match[1]) == 22 and int(match[2]) >= 12)
        ):
            raise AcceptanceError(3, "Node 22.12+ or 24+ is required")
        browser = run_command(
            [
                "node",
                "-e",
                "require('@playwright/test').chromium.launch({headless:true}).then(b=>b.close()).catch(()=>process.exit(3))",
            ],
            cwd=ROOT / "frontend",
            env=clean_environment(),
            timeout=20,
        )
        if browser.returncode:
            raise AcceptanceError(
                3,
                "Install frontend dependencies and Playwright Chromium "
                "with OS dependencies",
            )
    except (OSError, subprocess.TimeoutExpired):
        raise AcceptanceError(3, "Acceptance preflight failed") from None


def write_compose_env(
    manifest: Json, password: str, *, image_run_id: str | None = None
) -> None:
    run_id = str(manifest["run_id"])
    env = {
        "ACCEPTANCE_RUN_ID": run_id,
        "ACCEPTANCE_OWNER_NONCE": str(manifest["owner_nonce"]),
    }
    if manifest.get("suite") == "deployment":
        build_id = image_run_id or run_id
        env.update(
            {
                "RAG_ANCHOR_COMPOSE_DB_PASSWORD": password,
                "RAG_ANCHOR_CONSOLE_PORT": "0",
                "RAG_ANCHOR_APP_IMAGE": f"rag-anchor-acceptance-app:{build_id}",
                "RAG_ANCHOR_CONSOLE_IMAGE": f"rag-anchor-acceptance-console:{build_id}",
                "RAG_ANCHOR_EMBEDDING_PROVIDER": "fake",
                "RAG_ANCHOR_ANSWER_PROVIDER": "fake",
                "RAG_ANCHOR_DOCUMENT_IMPORTS_ENABLED": "1",
                "RAG_ANCHOR_PREVIEW_MAX_BYTES": str(deployment_upload_limit(manifest)),
                "RAG_ANCHOR_EVALUATION_ENABLED": "1"
                if deployment_evaluation(manifest)
                else "0",
            }
        )
        if deployment_pdf_ocr(manifest):
            env["RAG_ANCHOR_PDF_OCR_ENABLED"] = "0"
            env["RAG_ANCHOR_PDF_OCR_IMAGE"] = (
                f"rag-anchor-acceptance-pdf-ocr:{build_id}"
            )
    else:
        env["ACCEPTANCE_DB_PASSWORD"] = password
    env_file = run_path(run_id) / "private/compose.env"
    with env_file.open("x") as output:
        output.write("".join(f"{key}={value}\n" for key, value in env.items()))
    env_file.chmod(0o600)


@contextmanager
def deployment_stage(manifest: Json, name: str) -> Generator[None]:
    path = run_path(str(manifest["run_id"])) / "manifest.json"
    manifest["stage"] = name
    write_json(path, manifest)
    start = time.monotonic()
    yield
    manifest.setdefault("stages", {})[name] = round(time.monotonic() - start, 3)
    write_json(path, manifest)


def deployment_up(manifest: Json, *, build: bool) -> str:
    directory = run_path(str(manifest["run_id"])) / "private"
    if build:
        kinds = (
            ("app", "console", "pdf-ocr")
            if deployment_pdf_ocr(manifest)
            else ("app", "console")
        )
        manifest["images"] = [
            f"rag-anchor-acceptance-{kind}:{manifest['run_id']}" for kind in kinds
        ]
        write_json(directory.parent / "manifest.json", manifest)
    result = compose(
        manifest,
        ["up", "-d", "--build" if build else "--no-build"],
        timeout=900 if build else 180,
        check=False,
    )
    (directory / "deployment-compose.log").write_text(result.stdout + result.stderr)
    if result.returncode:
        raise AcceptanceError(3, "Deployment Compose startup failed")
    volume, _ = deployment_volume(manifest)
    images: dict[str, str] = {}
    for service in sorted(expected_services(manifest)):
        row = deployment_container(manifest, service)
        state: Json = row["State"]
        if service == "migrate":
            if state.get("Status") != "exited" or state.get("ExitCode") != 0:
                raise AcceptanceError(
                    3, "Deployment migration did not exit successfully"
                )
        elif state.get("Running") is not True:
            raise AcceptanceError(3, f"Deployment service is not running: {service}")
        if service == "postgres":
            require_database_mount(row, volume)
        images[service] = str(row["Image"])
    backend_roles = expected_services(manifest) - {"postgres", "console", "pdf-ocr"}
    if len({images[role] for role in backend_roles}) != 1:
        raise AcceptanceError(3, "Deployment backend images do not match")
    reported_roles = expected_services(manifest) - {"worker", "migrate"}
    used_images = {role: images[role] for role in sorted(reported_roles)}
    if manifest.get("image_ids", used_images) != used_images:
        raise AcceptanceError(3, "Deployment restarted with a different image")
    manifest["image_ids"] = used_images
    return f"http://127.0.0.1:{published_port(manifest, 'console', 80)}"


def deployment_container(manifest: Json, service: str) -> Json:
    containers = compose(manifest, ["ps", "-a", "-q", service]).stdout.split()
    if len(containers) != 1:
        raise AcceptanceError(3, f"Expected one deployment container for {service}")
    rows: list[Json] = json.loads(docker(["inspect", containers[0]]).stdout)
    row = rows[0]
    labels: Json = row["Config"]["Labels"]
    if (
        labels.get(RUN_LABEL) != manifest["run_id"]
        or labels.get(OWNER_LABEL) != manifest["owner_nonce"]
        or labels.get("com.docker.compose.project") != manifest["run_id"]
        or labels.get("com.docker.compose.service") != service
    ):
        raise AcceptanceError(2, f"Deployment container ownership mismatch: {service}")
    return row


def deployment_volume(manifest: Json) -> tuple[str, str]:
    found = resources(manifest)
    check_resources(manifest, found)
    volume = f"{manifest['run_id']}_rag_anchor_pgdata"
    allowed = {volume}
    if deployment_pdf_ocr(manifest):
        allowed.add(f"{manifest['run_id']}_pdf_ocr_socket")
    if volume not in found["volume"] or not set(found["volume"]) <= allowed:
        raise AcceptanceError(
            2, "Expected exactly one owned deployment database volume"
        )
    rows: list[Json] = json.loads(docker(["volume", "inspect", volume]).stdout)
    return volume, str(rows[0]["CreatedAt"])


def require_database_mount(postgres: Json, volume: str) -> None:
    if not any(
        mount.get("Type") == "volume"
        and mount.get("Name") == volume
        and mount.get("Destination") == "/var/lib/postgresql/data"
        for mount in cast(list[Json], postgres["Mounts"])
    ):
        raise AcceptanceError(
            2, "Deployment database is not mounted on its owned volume"
        )


def database_command(
    manifest: Json, command: list[str], **kwargs: Any
) -> subprocess.CompletedProcess[str]:
    return compose(
        manifest,
        [
            "exec",
            "-T",
            "postgres",
            "sh",
            "-ec",
            'exec "$@" --username "$POSTGRES_USER" --dbname "$POSTGRES_DB"',
            "rag-anchor",
            *command,
        ],
        **kwargs,
    )


def archive_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def create_deployment_backup(manifest: Json) -> tuple[Path, str]:
    volume, _ = deployment_volume(manifest)
    require_database_mount(deployment_container(manifest, "postgres"), volume)
    private = run_path(str(manifest["run_id"])) / "private"
    partial = private / "database.dump.tmp"
    archive = private / "database.dump"
    with partial.open("xb") as stream:
        partial.chmod(0o600)
        result = database_command(
            manifest,
            ["pg_dump", "--format=custom"],
            destination=stream,
            timeout=120,
            check=False,
        )
    if result.returncode:
        raise AcceptanceError(3, "PostgreSQL backup failed")
    with partial.open("rb") as stream:
        listing = compose(
            manifest,
            ["exec", "-T", "postgres", "pg_restore", "--list"],
            source=stream,
            timeout=45,
            check=False,
        )
    if listing.returncode or "TABLE public alembic_version " not in listing.stdout:
        raise AcceptanceError(3, "PostgreSQL backup table of contents is invalid")
    checksum = archive_digest(partial)
    partial.replace(archive)
    return archive, checksum


def allocate_restore_project(manifest: Json, secrets_to_hide: list[str]) -> Json:
    run_id = "rag-anchor-acceptance-" + uuid.uuid4().hex[:12]
    directory = run_path(run_id)
    ensure_unused(run_id)
    directory.mkdir(mode=0o700)
    (directory / "private").mkdir(mode=0o700)
    restored: Json = {
        "version": 1,
        "run_id": run_id,
        "owner_nonce": secrets.token_hex(16),
        "suite": "deployment",
        "stage": "restore_target",
        "cleaned": False,
        "images": [],
        "image_ids": manifest["image_ids"],
        "daemon": manifest["daemon"],
        "restore_parent": manifest["run_id"],
        "with_evaluation": deployment_evaluation(manifest),
        "with_pdf_ocr": deployment_pdf_ocr(manifest),
    }
    write_json(directory / "manifest.json", restored)
    manifest["restore_run_id"] = run_id
    write_json(run_path(str(manifest["run_id"])) / "manifest.json", manifest)
    password = secrets.token_urlsafe(24)
    secrets_to_hide.append(password)
    write_compose_env(restored, password, image_run_id=str(manifest["run_id"]))
    validate_topology(restored)
    return restored


def restore_deployment_backup(
    source: Json, target: Json, archive: Path, checksum: str
) -> None:
    if (
        source["run_id"] == target["run_id"]
        or target.get("restore_parent") != source["run_id"]
        or source["daemon"] != target.get("daemon")
        or source["daemon"] != daemon_identity()
    ):
        raise AcceptanceError(2, "Restore project must be an owned, separate project")
    source_volume, _ = deployment_volume(source)
    target_volume, _ = deployment_volume(target)
    source_postgres = deployment_container(source, "postgres")
    target_postgres = deployment_container(target, "postgres")
    if source_volume == target_volume or source_postgres["Id"] == target_postgres["Id"]:
        raise AcceptanceError(2, "Restore target shares the source database")
    require_database_mount(target_postgres, target_volume)
    target_containers = resources(target)["container"]
    if len(target_containers) != 1 or not str(target_postgres["Id"]).startswith(
        target_containers[0]
    ):
        raise AcceptanceError(
            2, "Only PostgreSQL may be running in the restore project"
        )
    table_count = database_command(
        target,
        [
            "psql",
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "SELECT count(*) FROM pg_catalog.pg_tables WHERE schemaname = 'public'",
        ],
    )
    if table_count.stdout.strip() != "0":
        raise AcceptanceError(2, "Restore target database is not empty")
    if archive_digest(archive) != checksum:
        raise AcceptanceError(2, "PostgreSQL backup checksum mismatch")
    with archive.open("rb") as stream:
        result = database_command(
            target,
            [
                "pg_restore",
                "--exit-on-error",
                "--single-transaction",
                "--no-owner",
                "--no-privileges",
            ],
            source=stream,
            timeout=180,
            check=False,
        )
    if result.returncode:
        raise AcceptanceError(3, "PostgreSQL restore failed")


def wait_for_api(client: Any) -> None:
    import httpx

    def healthy() -> bool:
        try:
            return bool(client.get("/health").status_code == 200)
        except httpx.HTTPError:
            return False

    wait_until(healthy, 120, "Same-origin API health")


def wait_for_worker(
    client: Any, manifest: Json, token: str, *, started_after: str | None = None
) -> None:
    worker_id = f"acceptance-worker-{manifest['owner_nonce']}"
    minimum = datetime.fromisoformat(started_after) if started_after else None

    def worker_ready() -> bool:
        status = request_json(client, "GET", "/api/v1/admin/ops/status", token=token)
        for row in cast(list[Json], status["workers"]):
            if row.get("worker_id") == worker_id and row.get("stale") is False:
                return (
                    minimum is None
                    or datetime.fromisoformat(row["updated_at"]) >= minimum
                )
        return False

    wait_until(worker_ready, 120, "Independent worker heartbeat")


def deployment_login(
    client: Any, username: str, password: str, secrets_to_hide: list[str]
) -> str:
    issued = request_json(
        client,
        "POST",
        "/api/v1/auth/login",
        body={"username": username, "password": password},
    )
    token = str(issued["token"])
    secrets_to_hide.append(token)
    return token


def switch_pdf_ocr(manifest: Json, console: str, enabled: bool) -> None:
    import httpx

    env_file = run_path(str(manifest["run_id"])) / "private/compose.env"
    env_file.write_text(
        re.sub(
            r"^RAG_ANCHOR_PDF_OCR_ENABLED=[01]$",
            f"RAG_ANCHOR_PDF_OCR_ENABLED={int(enabled)}",
            env_file.read_text(),
            flags=re.MULTILINE,
        )
    )
    compose(
        manifest,
        [
            "up",
            "-d",
            "--wait",
            "--wait-timeout",
            "90",
            "--no-deps",
            "--no-build",
            "--force-recreate",
            "api",
        ],
        timeout=110,
    )
    with httpx.Client(base_url=console, timeout=5, trust_env=False) as client:
        wait_for_api(client)


def verify_ocr_digests(manifest: Json, snapshot: Path) -> None:
    samples = cast(list[Json], json.loads(snapshot.read_text()))
    if len(samples) != 2:
        raise AcceptanceError(1, "OCR sample evidence is incomplete")
    expected = sorted(
        (
            str(row["revision"]),
            str(row["original_sha256"]),
            str(row["searchable_sha256"]),
        )
        for row in samples
    )
    query = b"""
    SELECT revision_id, encode(sha256(content_bytes), 'hex'),
           encode(sha256(searchable_pdf_bytes), 'hex')
    FROM document_revision_inputs
    WHERE revision_id IN (:'scan', :'mixed')
    ORDER BY revision_id;
    """
    with TemporaryFile() as commands:
        commands.write(query)
        commands.seek(0)
        rows = database_command(
            manifest,
            [
                "psql",
                "-qAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-v",
                f"scan={expected[0][0]}",
                "-v",
                f"mixed={expected[1][0]}",
            ],
            source=commands,
        ).stdout.splitlines()
    if [tuple(row.split("|")) for row in rows] != expected:
        raise AcceptanceError(1, "Original or searchable PDF digest changed")


def verify_ocr_restart(
    manifest: Json,
    console: str,
    username: str,
    password: str,
    secrets_to_hide: list[str],
) -> None:
    import httpx
    from pypdf import PdfReader, PdfWriter

    compose(manifest, ["restart", "pdf-ocr"], timeout=40)
    wait_until(
        lambda: (
            deployment_container(manifest, "pdf-ocr")["State"]["Health"]["Status"]
            == "healthy"
        ),
        45,
        "OCR socket after restart",
    )
    fixture = ROOT / "frontend/e2e/fixtures-data/ocr-scan.pdf"
    page = PdfReader(fixture).pages[0]
    writer = PdfWriter()
    for _ in range(12):
        writer.add_page(page)
    source = BytesIO()
    writer.write(source)
    with httpx.Client(base_url=console, timeout=10, trust_env=False) as client:
        wait_for_api(client)
        token = deployment_login(client, username, password, secrets_to_hide)
        upload = client.post(
            "/api/v1/admin/document-imports/file",
            headers={"Authorization": f"Bearer {token}"},
            data={"knowledge_base_id": "default", "request_key": "ocr-restart"},
            files={"file": ("ocr-restart.pdf", source.getvalue(), "application/pdf")},
        )
        if upload.status_code != 202:
            raise AcceptanceError(1, "OCR restart sample was not accepted")
        item = upload.json()["data"]
        status_path = "/api/v1/admin/document-imports/" + item["import_id"]
        wait_until(
            lambda: (
                request_json(client, "GET", status_path, token=token).get(
                    "processing_phase"
                )
                == "ocr"
            ),
            40,
            "OCR processing before Worker stop",
        )
        compose(manifest, ["kill", "--signal", "SIGKILL", "worker"])
        compose(manifest, ["start", "worker"])
        wait_for_job(client, token, str(item["job_id"]), "Reclaimed OCR import")
        job = request_json(
            client, "GET", "/api/v1/admin/jobs/" + item["job_id"], token=token
        )
        status = request_json(client, "GET", status_path, token=token)
        recognized = cast(Json, status.get("pdf_ocr") or {}).get("recognized_pages")
        if job.get("attempt") != 2 or recognized != list(range(1, 13)):
            raise AcceptanceError(
                1, "OCR restart did not reclaim and finish every page"
            )
        request_json(client, "POST", status_path + "/cancel", token=token)


def deployment_restart(manifest: Json, console: str) -> str:
    import httpx

    volume = deployment_volume(manifest)
    api_id = deployment_container(manifest, "api")["Id"]
    console_id = deployment_container(manifest, "console")["Id"]
    compose(
        manifest,
        ["up", "-d", "--no-deps", "--no-build", "--force-recreate", "api"],
        timeout=120,
    )
    if (
        deployment_container(manifest, "api")["Id"] == api_id
        or deployment_container(manifest, "console")["Id"] != console_id
    ):
        raise AcceptanceError(1, "API recreate did not preserve the running gateway")
    with httpx.Client(base_url=console, timeout=5, trust_env=False) as client:
        wait_for_api(client)
    compose(manifest, ["down"])
    if deployment_volume(manifest) != volume:
        raise AcceptanceError(1, "Compose down changed the deployment database volume")
    console = deployment_up(manifest, build=False)
    if deployment_volume(manifest) != volume:
        raise AcceptanceError(1, "Compose up changed the deployment database volume")
    return console


def verify_restarted_worker(
    manifest: Json,
    console: str,
    username: str,
    password: str,
    secrets_to_hide: list[str],
) -> None:
    import httpx

    started = str(deployment_container(manifest, "worker")["State"]["StartedAt"])
    with httpx.Client(base_url=console, timeout=5, trust_env=False) as client:
        wait_for_api(client)
        token = deployment_login(client, username, password, secrets_to_hide)
        wait_for_worker(client, manifest, token, started_after=started)


def build_pdf_ocr_rollback_image(manifest: Json) -> tuple[str, str]:
    run_id = str(manifest["run_id"])
    private = run_path(run_id) / "private"
    tag = f"rag-anchor-acceptance-rollback:{run_id}"
    manifest["images"].append(tag)
    write_json(private.parent / "manifest.json", manifest)
    with TemporaryFile() as archive:
        exported = run_command(
            ["git", "archive", "--format=tar", str(manifest["pdf_ocr_rollback_ref"])],
            env=clean_environment(),
            timeout=30,
            destination=archive,
        )
        if exported.returncode:
            raise AcceptanceError(
                3, "Pre-OCR commit is unavailable in local Git history"
            )
        archive.seek(0)
        built = docker(
            [
                "build",
                "--label",
                f"{RUN_LABEL}={run_id}",
                "--label",
                f"{OWNER_LABEL}={manifest['owner_nonce']}",
                "-t",
                tag,
                "-",
            ],
            source=archive,
            timeout=900,
            check=False,
        )
    (private / "build-rollback.log").write_text(built.stdout + built.stderr)
    if built.returncode:
        raise AcceptanceError(3, "Pre-OCR application image build failed")
    image_id = docker(["image", "inspect", "--format", "{{.Id}}", tag]).stdout.strip()
    return tag, image_id


def verify_pdf_ocr_rollback(
    manifest: Json,
    console: str,
    username: str,
    password: str,
    secrets_to_hide: list[str],
) -> str:
    import httpx

    run_id = str(manifest["run_id"])
    private = run_path(run_id) / "private"
    snapshot = private / "pdf-ocr.json"
    samples = cast(list[Json], json.loads(snapshot.read_text()))
    verify_backup_queue(console, username, password, secrets_to_hide)
    unfinished = database_command(
        manifest,
        [
            "psql",
            "-qAt",
            "-c",
            """SELECT count(*) FROM document_imports AS i
               JOIN jobs AS j ON j.id = i.job_id
               WHERE j.payload_json->>'pdf_ocr_policy' = 'auto-v1'
               AND i.preview_fingerprint IS NOT NULL AND i.receipt_json IS NULL
               AND i.discarded_at IS NULL AND i.expires_at > CURRENT_TIMESTAMP""",
        ],
    ).stdout.strip()
    if unfinished != "0":
        raise AcceptanceError(1, "Finish outstanding OCR previews before rollback")

    old_tag, old_id = build_pdf_ocr_rollback_image(manifest)
    current_id = str(manifest["image_ids"]["api"])
    if old_id == current_id:
        raise AcceptanceError(1, "Rollback requires a different application image")
    current_tag = f"rag-anchor-acceptance-app:{run_id}"
    volume = deployment_volume(manifest)
    version_query = ["psql", "-qAt", "-c", "SELECT version_num FROM alembic_version;"]
    schema = database_command(manifest, version_query).stdout.strip()
    env_file = private / "compose.env"
    release_config = env_file.read_text()
    legacy = {
        **manifest,
        "with_pdf_ocr": False,
        "with_evaluation": False,
        "legacy_rollback": True,
    }
    services = ["console", "api", "worker"]
    if deployment_evaluation(manifest):
        services.append("evaluation-worker")
    try:
        compose(manifest, ["stop", *services])
        verify_cold_rollback_queue(manifest)
        compose(manifest, ["down"])
        env_file.write_text(
            release_config.replace(
                f"RAG_ANCHOR_APP_IMAGE={current_tag}\n",
                f"RAG_ANCHOR_APP_IMAGE={old_tag}\n",
            )
            + f"RAG_ANCHOR_MIGRATE_IMAGE={current_tag}\n"
        )
        compose(
            legacy,
            ["up", "-d", "--no-build", "--wait", "--wait-timeout", "90"],
            timeout=110,
        )
        migration = deployment_container(legacy, "migrate")
        if (
            migration["Image"] != current_id
            or migration["State"].get("ExitCode") != 0
            or any(
                deployment_container(legacy, service)["Image"] != old_id
                for service in ("api", "worker")
            )
            or deployment_volume(manifest) != volume
            or database_command(legacy, version_query).stdout.strip() != schema
        ):
            raise AcceptanceError(
                1, "Cold rollback did not preserve the upgraded deployment"
            )

        legacy_console = f"http://127.0.0.1:{published_port(legacy, 'console', 80)}"
        started = str(deployment_container(legacy, "worker")["State"]["StartedAt"])
        with httpx.Client(
            base_url=legacy_console, timeout=5, trust_env=False
        ) as client:
            token = deployment_login(client, username, password, secrets_to_hide)
            wait_for_worker(client, legacy, token, started_after=started)
            for route in (
                "ask-conversations",
                "query-feedback",
                "evaluation/case-drafts/fixture",
            ):
                blocked = client.get(
                    f"/api/v1/admin/{route}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                if blocked.status_code != 503:
                    raise AcceptanceError(
                        1, "Legacy rollback did not block protected history"
                    )
            for sample in samples:
                detail = request_json(
                    client,
                    "GET",
                    "/api/v1/admin/documents/" + sample["document"],
                    token=token,
                )
                revisions = cast(list[Json], detail.get("revisions", []))
                if not any(
                    revision["id"] == sample["revision"] for revision in revisions
                ):
                    raise AcceptanceError(
                        1, "Pre-OCR API could not read the retained revision"
                    )
    finally:
        try:
            if env_file.read_text() != release_config:
                compose(legacy, ["down"])
        finally:
            env_file.write_text(release_config)

    console = deployment_up(manifest, build=False)
    verify_restarted_worker(manifest, console, username, password, secrets_to_hide)
    if deployment_volume(manifest) != volume:
        raise AcceptanceError(1, "Restoring the release changed its database volume")
    verify_ocr_digests(manifest, snapshot)
    with httpx.Client(base_url=console, timeout=10, trust_env=False) as client:
        token = deployment_login(client, username, password, secrets_to_hide)
        for sample in samples:
            download = client.get(
                f"/api/v1/admin/documents/{sample['document']}/searchable-pdf",
                headers={"Authorization": f"Bearer {token}"},
                params={"revision_id": sample["revision"]},
            )
            if download.status_code != 200 or (
                hashlib.sha256(download.content).hexdigest()
                != sample["searchable_sha256"]
            ):
                raise AcceptanceError(
                    1, "Searchable PDF download changed after rollback"
                )
    manifest["pdf_ocr_rollback"] = {
        "git_sha": manifest["pdf_ocr_rollback_ref"],
        "image_id": old_id,
    }
    return console


def verify_cold_rollback_queue(manifest: Json) -> None:
    """Check the retained volume after stopping all API and Worker containers."""
    unfinished = database_command(
        manifest,
        [
            "psql",
            "-qAt",
            "-c",
            "SELECT count(*) FROM jobs WHERE status IN ('pending', 'running')",
        ],
    ).stdout.strip()
    if unfinished != "0":
        raise AcceptanceError(
            1, "Finish all pending and running jobs before legacy rollback"
        )


def verify_backup_queue(
    console: str, username: str, password: str, secrets_to_hide: list[str]
) -> None:
    import httpx

    with httpx.Client(base_url=console, timeout=5, trust_env=False) as client:
        token = deployment_login(client, username, password, secrets_to_hide)
        for status in ("pending", "running"):
            jobs = request_json(
                client, "GET", f"/api/v1/admin/jobs?status={status}", token=token
            )
            if jobs["total"] != 0:
                raise AcceptanceError(1, "Deployment jobs must finish before backup")


def verify_source_after_restore(
    console: str,
    snapshot: Json,
    username: str,
    password: str,
    secrets_to_hide: list[str],
) -> None:
    import httpx

    library = str(snapshot["library"])
    with httpx.Client(base_url=console, timeout=10, trust_env=False) as client:
        token = deployment_login(client, username, password, secrets_to_hide)
        query = request_json(
            client,
            "POST",
            "/api/v1/query",
            body={
                "knowledge_base_id": library,
                "question": "ORBITAL_ACCEPTANCE",
                "top_k": 5,
            },
        )
        library_data = request_json(
            client, "GET", "/api/v1/admin/knowledge-bases/" + library, token=token
        )
        if (
            library_data["active_index_version_id"] != snapshot["index"]
            or query.get("no_answer") is not False
            or not any(
                cite.get("document_id") == snapshot["document"]
                and cite.get("chunk_id") == snapshot["chunk"]
                and "ORBITAL_ACCEPTANCE" in cite.get("snippet", "")
                for cite in cast(list[Json], query["citations"])
            )
        ):
            raise AcceptanceError(1, "Source query or index changed during restore")


def evaluation_history(
    console: str, username: str, password: str, secrets_to_hide: list[str]
) -> dict[str, tuple[str, str, int]]:
    import httpx

    prefix = "/api/v1/admin/evaluation/runs"
    with httpx.Client(base_url=console, timeout=10, trust_env=False) as client:
        token = deployment_login(client, username, password, secrets_to_hide)
        items = request_json(client, "GET", prefix + "?status=succeeded", token=token)[
            "items"
        ]
        history: dict[str, tuple[str, str, int]] = {}
        for item in items:
            run_id = str(item["run_id"])
            page = request_json(client, "GET", f"{prefix}/{run_id}/cases", token=token)
            count = int(page["total"])
            if count != item["case_count"] or count <= 0:
                raise AcceptanceError(1, "Stored evaluation details are incomplete")
            history[run_id] = (
                str(item["dataset_version_id"]),
                str(item["index_id"]),
                count,
            )
        if len(history) < 2:
            raise AcceptanceError(1, "Both evaluation runs must be readable")
        return history


def run_deployment(
    manifest: Json, username: str, password: str, secrets_to_hide: list[str]
) -> None:
    manifest["git_sha"] = run_command(
        ["git", "rev-parse", "HEAD"], env=clean_environment(), timeout=10
    ).stdout.strip()
    manifest["worktree_dirty"] = bool(
        run_command(
            ["git", "status", "--porcelain"], env=clean_environment(), timeout=10
        ).stdout.strip()
    )
    manifest["compose_version"] = docker(
        ["compose", "version", "--short"]
    ).stdout.strip()
    manifest["services"] = sorted(expected_services(manifest))
    with deployment_stage(manifest, "startup"):
        console = deployment_up(manifest, build=True)
        verify_console(console)
        verify_deployment_gateway(console)
    with deployment_stage(manifest, "initial"):
        initialize_live(manifest, console, username, password, secrets_to_hide)
        deployment_browser(manifest, console, username, password, "initial")
    history: dict[str, tuple[str, str, int]] = {}
    if deployment_evaluation(manifest):
        with deployment_stage(manifest, "evaluation"):
            verify_evaluation_upload_limits(
                console,
                username,
                password,
                secrets_to_hide,
                deployment_upload_limit(manifest),
            )
            deployment_browser(manifest, console, username, password, "evaluation")
            history = evaluation_history(console, username, password, secrets_to_hide)
            manifest["evaluation_browser"] = {
                "file": "evaluation.deployment.spec.ts",
                "title": "evaluation deployment smoke",
                "status": "passed",
            }

    private = run_path(str(manifest["run_id"])) / "private"
    with_ocr = deployment_pdf_ocr(manifest)
    if with_ocr:
        with deployment_stage(manifest, "pdf-ocr"):
            switch_pdf_ocr(manifest, console, True)
            deployment_browser(manifest, console, username, password, "pdf-ocr")
            verify_ocr_digests(manifest, private / "pdf-ocr.json")
            verify_ocr_restart(manifest, console, username, password, secrets_to_hide)
        manifest["pdf_ocr_checks"] = {"initial": "passed", "reclaimed": "passed"}
    with deployment_stage(manifest, "restart"):
        if with_ocr:
            switch_pdf_ocr(manifest, console, False)
        console = deployment_restart(manifest, console)
        verify_restarted_worker(manifest, console, username, password, secrets_to_hide)
        deployment_browser(manifest, console, username, password, "restart")
        if with_ocr:
            deployment_browser(manifest, console, username, password, "pdf-ocr-reload")
            manifest["pdf_ocr_checks"]["restart"] = "passed"
    if with_ocr:
        with deployment_stage(manifest, "pdf-ocr-rollback"):
            console = verify_pdf_ocr_rollback(
                manifest, console, username, password, secrets_to_hide
            )
            manifest["pdf_ocr_checks"]["rollback"] = "passed"
    with deployment_stage(manifest, "backup"):
        verify_backup_queue(console, username, password, secrets_to_hide)
        archive, checksum = create_deployment_backup(manifest)
    with deployment_stage(manifest, "restore"):
        restored = allocate_restore_project(manifest, secrets_to_hide)
        compose(
            restored,
            ["up", "-d", "--wait", "--wait-timeout", "120", "postgres"],
            timeout=140,
        )
        restore_deployment_backup(manifest, restored, archive, checksum)
        restored_console = deployment_up(restored, build=False)
        verify_restarted_worker(
            restored, restored_console, username, password, secrets_to_hide
        )
        snapshot = cast(Json, json.loads((private / "citation.json").read_text()))
        restore_private = run_path(str(restored["run_id"])) / "private"
        write_json(restore_private / "citation.json", snapshot)
        deployment_browser(restored, restored_console, username, password, "restore")
        if with_ocr:
            ocr_snapshot = private / "pdf-ocr.json"
            verify_ocr_digests(restored, ocr_snapshot)
            shutil.copyfile(ocr_snapshot, restore_private / "pdf-ocr.json")
            (restore_private / "pdf-ocr.json").chmod(0o600)
            deployment_browser(
                restored, restored_console, username, password, "pdf-ocr-reload"
            )
            manifest["pdf_ocr_checks"]["restore"] = "passed"
        if (
            history
            and evaluation_history(
                restored_console, username, password, secrets_to_hide
            )
            != history
        ):
            raise AcceptanceError(1, "Restored evaluation history changed")

        verify_source_after_restore(
            console, snapshot, username, password, secrets_to_hide
        )


def execute_run(args: argparse.Namespace) -> int:
    if args.with_evaluation and args.suite != "deployment":
        raise AcceptanceError(2, "--with-evaluation requires the deployment suite")
    deployment_pdf_ocr({"with_pdf_ocr": args.with_pdf_ocr, "suite": args.suite})
    if args.with_pdf_ocr and not re.fullmatch(
        r"[a-f0-9]{40}(?:[a-f0-9]{24})?", args.pdf_ocr_rollback_ref
    ):
        raise AcceptanceError(2, "PDF OCR rollback ref must be a full Git commit SHA")
    if args.case and args.suite != "backend":
        raise AcceptanceError(2, "--case is only valid for backend TDD runs")
    run_id = args.run_id or "rag-anchor-acceptance-" + uuid.uuid4().hex[:12]
    directory = run_path(run_id)
    if directory.exists():
        raise AcceptanceError(2, "Run ID already exists; use a fresh run")
    if sys.version_info[:2] != (3, 12):
        raise AcceptanceError(2, "Use Python 3.12 via uv")
    preflight(args.suite)
    ensure_unused(run_id)
    manifest: Json = {
        "version": 1,
        "run_id": run_id,
        "owner_nonce": secrets.token_hex(16),
        "suite": args.suite,
        "case": args.case,
        "with_evaluation": args.with_evaluation,
        "with_pdf_ocr": args.with_pdf_ocr,
        "stage": "preflight",
        "cleaned": False,
        "images": [],
        "daemon": daemon_identity(),
    }
    if args.with_pdf_ocr:
        manifest["pdf_ocr_rollback_ref"] = args.pdf_ocr_rollback_ref
    directory.mkdir(parents=True, mode=0o700)
    (directory / "private").mkdir(mode=0o700)
    write_json(directory / "manifest.json", manifest)
    database_password = secrets.token_urlsafe(24)
    admin_password = secrets.token_urlsafe(24)
    admin_username = "acceptance_" + secrets.token_hex(6)
    secret_values = [database_password, admin_password]
    write_compose_env(manifest, database_password)
    code = 0
    previous_handlers = {
        sig: signal.getsignal(sig)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGALRM)
    }

    def interrupted(_signum: int, _frame: object) -> None:
        raise AcceptanceError(3, "Acceptance interrupted")

    for sig in previous_handlers:
        signal.signal(sig, interrupted)
    signal.alarm(1800)
    try:
        validate_topology(manifest)
        if args.suite == "deployment":
            run_deployment(manifest, admin_username, admin_password, secret_values)
        else:
            if args.suite == "backend":
                services = ["postgres", "migrate"]
            elif args.suite == "contract":
                services = ["console"]
            else:
                services = ["postgres", "migrate", "api", "worker", "console"]
            manifest["stage"] = "start"
            write_json(directory / "manifest.json", manifest)
            prepare_services(manifest, services)
            env = clean_environment()
            if args.suite == "backend":
                port = published_port(manifest, "postgres", 5432)
                database_url = f"postgresql+psycopg://rag_anchor_acceptance:{database_password}@127.0.0.1:{port}/rag_anchor_acceptance"
                env.update(fixed_app_environment(database_url))
                from check_management_reports import BACKEND_FILE, BACKEND_NAMES

                if args.case == "regression":
                    targets = ["tests"]
                elif args.case:
                    targets = [BACKEND_FILE + "::" + BACKEND_NAMES[args.case]]
                else:
                    targets = [
                        BACKEND_FILE,
                        "tests/embeddings/test_indexing.py",
                        "tests/integration/test_embedding_persistence.py",
                    ]
                report = directory / "private/backend.xml"
                code = (
                    1
                    if run_logged(
                        manifest,
                        [
                            "uv",
                            "run",
                            "pytest",
                            *targets,
                            "-q",
                            "--junitxml=" + str(report),
                        ],
                        env,
                        "backend",
                        900,
                    )
                    else 0
                )
                verifier = [
                    "uv",
                    "run",
                    "python",
                    "scripts/check_management_reports.py",
                    "--suite",
                    "backend",
                    "--report",
                    str(report),
                ]
                if args.case:
                    verifier.extend(["--case", args.case])
                if (
                    run_logged(
                        manifest, verifier, clean_environment(), "backend-report", 30
                    )
                    and not code
                ):
                    code = 4
            else:
                code = run_browser_suites(
                    manifest, env, admin_username, admin_password, secret_values
                )
        manifest["stage"] = "verified"
    except AcceptanceError as exc:
        code = exc.code
        manifest["error"] = str(exc)
    except Exception as exc:  # noqa: BLE001 - lifecycle must retain cleanup
        code = 3
        manifest["error"] = type(exc).__name__
    finally:
        signal.alarm(240)
        if code and args.suite == "deployment":
            manifest["failed_stage"] = manifest["stage"]
            for path in (directory / "private").glob("deployment-*.log"):
                print(
                    redact(path.read_text(errors="replace")[-2500:], secret_values),
                    file=sys.stderr,
                )
        manifest["code"] = code
        manifest["result"] = "passed" if code == 0 else "failed"
        write_json(directory / "manifest.json", manifest)
        try:
            if args.suite != "deployment":
                collect_service_logs(manifest)
        except AcceptanceError:
            code = code or 3
        try:
            export_reports(manifest, secret_values)
        except Exception:  # noqa: BLE001 - fail closed on artifact errors
            code = code or 4
            manifest["artifact_error"] = "Artifact export rejected"
        try:
            cleanup(run_id)
            manifest["cleaned"] = True
        except AcceptanceError as exc:
            manifest["cleanup_error"] = str(exc)
            code = code or 5
        manifest["code"] = code
        manifest["result"] = "passed" if code == 0 else "failed"
        manifest["stage"] = "finished"
        write_json(directory / "manifest.json", manifest)
        public = directory / "public"
        if public.exists():
            public_summary(public, manifest)
        if manifest["cleaned"]:
            shutil.rmtree(directory / "private", ignore_errors=True)
    signal.alarm(0)
    for sig, handler in previous_handlers.items():
        signal.signal(sig, handler)
    print(
        json.dumps(
            {
                "run_id": run_id,
                "code": code,
                "result": manifest["result"],
                "cleaned": manifest["cleaned"],
                "report": str(directory / "public"),
            }
        )
    )
    if code and manifest.get("error"):
        print(str(manifest["error"]), file=sys.stderr)
    if code:
        public = directory / "public"
        for name in (
            ("build-migrate.log", "build-console.log")
            if str(manifest.get("error", "")).startswith(
                "Acceptance image build failed"
            )
            else ("backend.log",)
        ):
            path = public / name
            if path.exists():
                print(path.read_text()[-3500:], file=sys.stderr)
    return code


def request_json(
    client: Any,
    method: str,
    path: str,
    *,
    expected: int = 200,
    token: str | None = None,
    body: Json | None = None,
) -> Json:
    try:
        response = client.request(
            method,
            path,
            headers={"Authorization": "Bearer " + token} if token else {},
            json=body,
        )
        if response.status_code != expected:
            raise AcceptanceError(
                3, f"Acceptance HTTP {response.status_code} at {path}"
            )
        raw_data: object = response.json()
        if not isinstance(raw_data, dict):
            raise AcceptanceError(3, "Invalid API envelope")
        data = cast(Json, raw_data)
        if data.get("code") != 10000 or not isinstance(data.get("data"), dict):
            raise AcceptanceError(3, "Invalid acceptance API envelope")
        return cast(Json, data["data"])
    except AcceptanceError:
        raise
    except Exception:
        raise AcceptanceError(3, "Acceptance HTTP request failed") from None


def verify_deployment_gateway(console: str) -> None:
    import httpx

    with httpx.Client(base_url=console, timeout=10, trust_env=False) as client:
        for path in ("/", "/console"):
            response = client.get(path)
            if (
                response.status_code != 302
                or response.headers.get("location") != "/console/"
            ):
                raise AcceptanceError(1, f"Same-origin console redirect failed: {path}")
        if request_json(client, "GET", "/health").get("status") != "ok":
            raise AcceptanceError(1, "Same-origin health response failed")
        response = client.get("/openapi.json")
        if response.status_code != 200 or "/api/v1/query" not in response.json().get(
            "paths", {}
        ):
            raise AcceptanceError(1, "Same-origin OpenAPI response failed")


def wait_for_job(client: Any, token: str, job_id: str, description: str) -> None:
    def finished() -> bool:
        job = request_json(client, "GET", "/api/v1/admin/jobs/" + job_id, token=token)
        status = job.get("status")
        if status in {"failed", "cancelled"}:
            raise AcceptanceError(1, f"{description} terminated: {status}")
        if status not in {"pending", "running", "succeeded"}:
            raise AcceptanceError(3, "Unknown job state")
        return status == "succeeded"

    wait_until(finished, 120, description)


def verify_upload_limits(client: Any, token: str, boundary: int) -> None:
    text_path = "/api/v1/admin/document-previews"
    binary_path = "/api/v1/admin/document-imports/file"
    capabilities = request_json(
        client,
        "GET",
        "/api/v1/admin/document-imports/capabilities?knowledge_base_id=default",
        token=token,
    )
    if capabilities.get("max_file_bytes") != boundary:
        raise AcceptanceError(1, "Advertised upload limit did not match deployment")
    text = b"# Deployment fixture\n\nORBITAL_ACCEPTANCE\n"
    headers = {"Authorization": "Bearer " + token}

    def upload(path: str, filename: str, content: bytes, expected: int) -> Json:
        response = client.post(
            path,
            headers=headers,
            data={"knowledge_base_id": "default", "request_key": uuid.uuid4().hex},
            files={"file": (filename, content)},
            timeout=45,
        )
        if response.status_code != expected:
            raise AcceptanceError(
                1,
                f"Upload boundary expected {expected}, got {response.status_code}"
                f" on {path}",
            )
        payload = cast(Json, response.json())
        if payload.get("code") != (
            40001 if expected >= 400 else 10000
        ) or not payload.get("trace_id"):
            raise AcceptanceError(
                1, f"Upload boundary response lacked the expected envelope: {path}"
            )
        return payload

    upload(text_path, "limit.md", text.ljust(boundary, b" "), 200)
    upload(text_path, "too-large.md", text.ljust(boundary + 1, b" "), 422)
    file = ROOT / "frontend/e2e/fixtures-data/import-sample.docx"
    binary = upload(binary_path, file.name, file.read_bytes(), 202)
    wait_for_job(client, token, str(binary["data"]["job_id"]), "Binary preview")
    upload(binary_path, file.name, b"X" * (boundary + 1), 413)
    result = upload(
        text_path, "gateway-limit.md", b"X" * (boundary + MULTIPART_OVERHEAD_BYTES), 413
    )
    if (
        result.get("data", {}).get("errors", [{}])[0].get("msg")
        != GATEWAY_BODY_LIMIT_MESSAGE
    ):
        raise AcceptanceError(
            1, "Oversize multipart response did not come from the gateway"
        )


def verify_evaluation_upload_limits(
    console: str,
    username: str,
    password: str,
    secrets_to_hide: list[str],
    boundary: int,
) -> None:
    import httpx

    endpoints = ("", "/validate", "/budget-check/versions")
    with httpx.Client(base_url=console, timeout=20, trust_env=False) as client:
        token = deployment_login(client, username, password, secrets_to_hide)
        for suffix in endpoints:
            for size, expected_location in (
                (boundary + 1, ["body", "file"]),
                (boundary + MULTIPART_OVERHEAD_BYTES + 1, ["body"]),
            ):
                result = client.post(
                    "/api/v1/admin/evaluation/datasets" + suffix,
                    headers={"Authorization": "Bearer " + token},
                    data={
                        "source_knowledge_base_id": "default",
                        "name": "Synthetic budget",
                    },
                    files={"file": ("budget.csv", b"x" * size, "text/csv")},
                )
                try:
                    envelope = result.json()
                    error = envelope["data"]["errors"][0]
                    trace_id = envelope["trace_id"]
                    code = envelope["code"]
                    location = error["loc"]
                    message = error["msg"]
                except (ValueError, TypeError, KeyError, IndexError):
                    raise AcceptanceError(
                        1, "Evaluation upload limit envelope missing"
                    ) from None
                if (
                    result.status_code != 413
                    or code != 40001
                    or not isinstance(trace_id, str)
                    or not trace_id.strip()
                    or location != expected_location
                    or (
                        expected_location == ["body"]
                        and message != GATEWAY_BODY_LIMIT_MESSAGE
                    )
                ):
                    raise AcceptanceError(
                        1, "Evaluation upload limit did not use the expected layer"
                    )


def deployment_browser(
    manifest: Json, console: str, username: str, password: str, phase: str
) -> None:
    from check_management_reports import (
        DEPLOYMENT_BROWSER_CASES,
        check_deployment_browser,
    )

    run_id = str(manifest["run_id"])
    private = run_path(run_id) / "private"
    manifest["browser_phase"] = phase
    write_json(private.parent / "manifest.json", manifest)
    report = private / f"deployment-{phase}.json"
    env = {
        **clean_environment(),
        "E2E_BASE_URL": console,
        "E2E_RUN_ID": run_id,
        "E2E_PRIVATE_DIR": str(private),
        "E2E_SUITE": "deployment",
        "E2E_DEPLOYMENT_PHASE": phase,
        "E2E_ADMIN_USERNAME": username,
        "E2E_ADMIN_PASSWORD": password,
        "PLAYWRIGHT_JSON_OUTPUT_FILE": str(report),
    }
    if run_logged(
        manifest,
        [
            "npx",
            "--no-install",
            "playwright",
            "test",
            "--project",
            "deployment",
            "--grep",
            DEPLOYMENT_BROWSER_CASES[phase],
        ],
        env,
        f"deployment-browser-{phase}",
        210 if phase == "pdf-ocr" else 180,
        cwd=ROOT / "frontend",
    ):
        raise AcceptanceError(1, f"Deployment browser failed: {phase}")
    try:
        check_deployment_browser(report, phase)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise AcceptanceError(
            4, f"Deployment browser report rejected: {phase}"
        ) from exc


def initialize_live(
    manifest: Json,
    api_url: str,
    username: str,
    password: str,
    secrets_to_hide: list[str],
) -> None:
    import httpx

    with httpx.Client(base_url=api_url, timeout=5, trust_env=False) as client:
        wait_for_api(client)
        deployment = manifest.get("suite") == "deployment"
        if deployment:
            ready = client.get("/ready")
            if ready.status_code != 503 or ready.json().get("code") != 40901:
                raise AcceptanceError(
                    1, "Unindexed default library did not report 503/40901"
                )
        credentials = {"username": username, "password": password}
        issued = request_json(
            client,
            "POST",
            "/api/v1/auth/bootstrap",
            body=credentials,
        )
        if deployment:
            repeated = client.post("/api/v1/auth/bootstrap", json=credentials)
            if repeated.status_code != 409:
                raise AcceptanceError(
                    1, "Second administrator bootstrap did not return 409"
                )
        token = str(issued["token"])
        secrets_to_hide.append(token)
        headers = {"Authorization": "Bearer " + token}
        wait_for_worker(client, manifest, token)
        job = request_json(
            client,
            "POST",
            "/api/v1/admin/knowledge-bases/default/reindex",
            expected=202,
            token=token,
        )

        wait_for_job(client, token, str(job["id"]), "Default empty index")
        wait_until(
            lambda: client.get("/ready").status_code == 200, 60, "Query readiness"
        )
        empty = request_json(
            client,
            "POST",
            "/api/v1/query",
            body={
                "knowledge_base_id": "default",
                "question": "ORBITAL_ACCEPTANCE",
                "top_k": 1,
            },
        )
        if (
            empty.get("no_answer") is not True
            or empty.get("answer") is not None
            or empty.get("citations") != []
        ):
            raise AcceptanceError(1, "Default empty index query was not empty")
        if deployment:
            verify_upload_limits(client, token, deployment_upload_limit(manifest))
        # Bootstrap proves this is a fresh instance; browsers must log in normally.
        response = client.post("/api/v1/auth/logout", headers=headers)
        if response.status_code != 200:
            raise AcceptanceError(3, "Bootstrap session revocation failed")
        manifest["worker_verified"] = True
        manifest["default_index_verified"] = True


def verify_console(url: str) -> None:
    import httpx

    with httpx.Client(base_url=url, timeout=5, trust_env=False) as client:

        def online() -> bool:
            try:
                return client.get("/console/login").status_code == 200
            except httpx.HTTPError:
                return False

        wait_until(online, 60, "Console readiness")
        response = client.get("/console/login")
        csp = response.headers.get("content-security-policy", "")
        if (
            "script-src 'self'" not in csp
            or response.headers.get("x-content-type-options") != "nosniff"
        ):
            raise AcceptanceError(3, "Console security headers missing")
        assets = re.findall(r'src="(/console/static/[^"]+\.js)"', response.text)
        if not assets:
            raise AcceptanceError(3, "Console JavaScript entry missing")
        script = client.get(assets[0])
        if script.status_code != 200 or "javascript" not in script.headers.get(
            "content-type", ""
        ):
            raise AcceptanceError(3, "Console JavaScript MIME failed")
        if (
            client.get("/console/static/missing-acceptance.js").status_code != 404
            or client.get("/console/knowledge-bases/42/documents").status_code != 200
        ):
            raise AcceptanceError(3, "Static/history route ordering failed")


def run_browser_suites(
    manifest: Json,
    env: dict[str, str],
    username: str,
    password: str,
    secrets_to_hide: list[str],
) -> int:
    directory = run_path(str(manifest["run_id"]))
    console_url = "http://127.0.0.1:" + str(published_port(manifest, "console", 80))
    verify_console(console_url)
    env.update(
        {
            "E2E_BASE_URL": console_url,
            "E2E_RUN_ID": str(manifest["run_id"]),
            "E2E_PRIVATE_DIR": str(directory / "private"),
        }
    )
    selected = (
        ["contract", "live"] if manifest["suite"] == "all" else [str(manifest["suite"])]
    )
    code = 0
    for suite in selected:
        if suite == "live":
            api_url = "http://127.0.0.1:" + str(published_port(manifest, "api", 8000))
            initialize_live(manifest, api_url, username, password, secrets_to_hide)
            env.update({"E2E_ADMIN_USERNAME": username, "E2E_ADMIN_PASSWORD": password})
        manifest["stage"] = suite
        write_json(directory / "manifest.json", manifest)
        report = directory / "private" / (suite + ".json")
        child_env = {
            **env,
            "PLAYWRIGHT_JSON_OUTPUT_FILE": str(report),
            "E2E_SUITE": suite,
        }
        result = run_logged(
            manifest,
            [
                "npx",
                "playwright",
                "test",
                "--config=playwright.config.ts",
                "--project=" + suite,
            ],
            child_env,
            suite,
            900,
            cwd=ROOT / "frontend",
        )
        if result:
            code = 1
        checked = run_logged(
            manifest,
            [
                sys.executable,
                "scripts/check_management_reports.py",
                "--suite",
                suite,
                "--report",
                str(report),
            ],
            clean_environment(),
            suite + "-report",
            30,
        )
        if checked and not code:
            code = 4
        if code:
            return code
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "run"):
        command = sub.add_parser(name)
        command.add_argument("--suite", choices=SUITES, default="all")
        command.add_argument("--with-evaluation", action="store_true")
        command.add_argument("--with-pdf-ocr", action="store_true")
        if name == "run":
            command.add_argument("--run-id")
            command.add_argument("--case", choices=CASES)
            command.add_argument(
                "--pdf-ocr-rollback-ref",
                default=PDF_OCR_ROLLBACK_REF,
                help="Full Git SHA of the pre-OCR release for the rollback check",
            )
    command = sub.add_parser("cleanup")
    command.add_argument("--run-id", required=True)
    args = parser.parse_args()
    try:
        if args.command == "cleanup":

            def expired(_signum: int, _frame: object) -> None:
                raise AcceptanceError(5, "Owned cleanup deadline exceeded")

            previous = signal.signal(signal.SIGALRM, expired)
            signal.alarm(240)
            try:
                cleanup(args.run_id)
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, previous)
            return 0
        if args.command == "plan":
            deployment = {
                "suite": args.suite,
                "with_evaluation": args.with_evaluation,
                "with_pdf_ocr": args.with_pdf_ocr,
            }
            deployment_evaluation(deployment)
            deployment_pdf_ocr(deployment)
            selected = {
                "backend": ["postgres", "migrate"],
                "contract": ["console"],
                "live": sorted(SERVICES),
                "all": sorted(SERVICES),
                "deployment": sorted(expected_services(deployment)),
            }
            print(
                json.dumps(
                    {
                        "suite": args.suite,
                        "services": selected[args.suite],
                        "bind_address": "127.0.0.1",
                        "development_target": False,
                    }
                )
            )
            return 0
        return execute_run(args)
    except AcceptanceError as exc:
        print(str(exc), file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    raise SystemExit(main())
