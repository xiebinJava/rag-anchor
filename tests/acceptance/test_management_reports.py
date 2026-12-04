"""Verify report completeness through the report-checking CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_complete_unit_report_is_accepted(tmp_path: Path) -> None:
    report = tmp_path / "unit.json"
    report.write_text(
        json.dumps(
            {
                "success": True,
                "testResults": [
                    {
                        "name": "src/lib/api/client.test.ts",
                        "assertionResults": [
                            {"fullName": tag, "status": "passed"}
                            for tag in ("U01", "U02", "U03")
                        ],
                    },
                    {
                        "name": "src/features/knowledge-bases/requestErrors.test.ts",
                        "assertionResults": [
                            {"fullName": tag, "status": "passed"}
                            for tag in ("U04", "U05")
                        ],
                    },
                    {
                        "name": "src/features/knowledge-bases/presentation.test.ts",
                        "assertionResults": [{"fullName": "U06", "status": "passed"}],
                    },
                    {
                        "name": "src/features/knowledge-bases/pagination.test.ts",
                        "assertionResults": [{"fullName": "U07", "status": "passed"}],
                    },
                ],
            }
        )
    )
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/check_management_reports.py"),
            "--suite",
            "unit",
            "--report",
            str(report),
        ],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_complete_backend_report_is_accepted(tmp_path: Path) -> None:
    report = tmp_path / "backend.xml"
    names = (
        "test_nondefault_config_publishes",
        "test_changed_default_does_not_relabel_old_revision",
        "test_mixed_configs_publish_without_reparse",
        "test_fingerprint_stable_for_order_and_duplicates",
        "test_failed_build_keeps_previous_active_index",
        "test_legacy_and_empty_snapshot_remain_compatible",
    )
    report.write_text(
        "<testsuites><testsuite>"
        + "".join(
            '<testcase name="'
            + name
            + '" classname="tests.integration.test_management_snapshot_configs"/>'
            for name in names
        )
        + '<testcase name="test_cancel_checkpoint_runs_before_publish" '
        'classname="tests.embeddings.test_indexing"/>'
        + '<testcase name="test_provider_failure_leaves_prior_active_index" '
        'classname="tests.integration.test_embedding_persistence"/>'
        + '<testcase name="test_index_persists_embeddings_and_publishes" '
        'classname="tests.integration.test_embedding_persistence"/>'
        + "</testsuite></testsuites>"
    )
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/check_management_reports.py"),
            "--suite",
            "backend",
            "--report",
            str(report),
        ],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_complete_browser_report_is_accepted(tmp_path: Path) -> None:
    report = tmp_path / "browser.json"
    report.write_text(
        (Path(__file__).with_name("fixtures") / "browser-contract.json").read_text()
    )
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/check_management_reports.py"),
            "--suite",
            "contract",
            "--report",
            str(report),
        ],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_backend_report_cannot_omit_original_publication_regressions(
    tmp_path: Path,
) -> None:
    report = tmp_path / "backend.xml"
    names = (
        "test_nondefault_config_publishes",
        "test_changed_default_does_not_relabel_old_revision",
        "test_mixed_configs_publish_without_reparse",
        "test_fingerprint_stable_for_order_and_duplicates",
        "test_failed_build_keeps_previous_active_index",
        "test_legacy_and_empty_snapshot_remain_compatible",
    )
    report.write_text(
        "<testsuites><testsuite>"
        + "".join(
            '<testcase name="'
            + name
            + '" classname="tests.integration.test_management_snapshot_configs"/>'
            for name in names
        )
        + "</testsuite></testsuites>"
    )
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/check_management_reports.py"),
            "--suite",
            "backend",
            "--report",
            str(report),
        ],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1


@pytest.mark.parametrize(
    "defect", ["missing", "skipped", "xfail", "retry", "failed", "fatal", "malformed"]
)
def test_incomplete_browser_reports_fail_closed(tmp_path: Path, defect: str) -> None:
    report = tmp_path / "browser.json"
    fixture: dict[str, Any] = json.loads(
        (Path(__file__).with_name("fixtures") / "browser-contract.json").read_text()
    )
    specs: list[dict[str, Any]] = fixture["suites"][0]["specs"]
    if defect == "missing":
        specs.pop()
    elif defect == "xfail":
        specs[0]["tests"][0]["expectedStatus"] = "failed"
    elif defect == "retry":
        specs[0]["tests"][0]["results"] = [
            {"status": "failed"},
            {"status": "passed", "retry": 1},
        ]
    elif defect in {"skipped", "failed"}:
        specs[0]["tests"][0]["results"][0]["status"] = defect
    value = {
        "errors": ["failed"] if defect == "fatal" else [],
        "suites": [{"specs": specs}],
    }
    report.write_text("not-json" if defect == "malformed" else json.dumps(value))
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/check_management_reports.py"),
            "--suite",
            "contract",
            "--report",
            str(report),
        ],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1


@pytest.mark.parametrize("suite", ["unit", "backend", "contract", "live"])
def test_empty_reports_never_satisfy_a_gate(tmp_path: Path, suite: str) -> None:
    report = tmp_path / "empty"
    report.write_text("<testsuites/>" if suite == "backend" else "{}")
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/check_management_reports.py"),
            "--suite",
            suite,
            "--report",
            str(report),
        ],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1


def test_each_required_browser_subscenario_must_be_present(tmp_path: Path) -> None:
    value = json.loads(
        (Path(__file__).with_name("fixtures") / "browser-contract.json").read_text()
    )
    specs = value["suites"][0]["specs"]
    specs[:] = [
        spec for spec in specs if not spec["title"].startswith("C03 commit uncertain")
    ]
    report = tmp_path / "missing-uncertain.json"
    report.write_text(json.dumps(value))
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/check_management_reports.py"),
            "--suite",
            "contract",
            "--report",
            str(report),
        ],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1


@pytest.mark.parametrize("defect", [None, "missing", "failed", "dirty", "archive"])
def test_deployment_report_requires_every_stage_and_safe_artifacts(
    tmp_path: Path, defect: str | None
) -> None:
    public = tmp_path / "public"
    public.mkdir()
    report = public / "summary.json"
    sha = "a" * 40
    stages = dict.fromkeys(("startup", "initial", "restart", "backup", "restore"), 0.5)
    if defect == "missing":
        del stages["restore"]
    report.write_text(
        json.dumps(
            {
                "suite": "deployment",
                "stage": "finished",
                "result": "failed" if defect == "failed" else "passed",
                "code": 1 if defect == "failed" else 0,
                "cleaned": True,
                "worktree_dirty": defect == "dirty",
                "stages": stages,
                "git_sha": sha,
                "compose_version": "5.6.1",
                "image_ids": dict.fromkeys(
                    ("api", "console", "postgres"), "sha256:" + "a" * 64
                ),
            }
        )
    )
    (public / "index.html").write_text("<!doctype html>")
    if defect == "archive":
        (public / "sensitive.dump").write_text("synthetic")
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/check_management_reports.py"),
            "--suite",
            "deployment",
            "--report",
            str(report),
            "--expected-sha",
            sha,
        ],
        capture_output=True,
        check=False,
    )
    assert result.returncode == (0 if defect is None else 1), result.stderr


@pytest.mark.parametrize(
    "missing", [None, "initial", "reclaimed", "restart", "restore", "rollback"]
)
def test_ocr_deployment_report_requires_each_ocr_check(
    tmp_path: Path, missing: str | None
) -> None:
    public = tmp_path / "public"
    public.mkdir()
    report = public / "summary.json"
    checks = {
        step: "passed"
        for step in ("initial", "reclaimed", "restart", "restore", "rollback")
        if step != missing
    }
    report.write_text(
        json.dumps(
            {
                "suite": "deployment",
                "stage": "finished",
                "result": "passed",
                "code": 0,
                "cleaned": True,
                "git_sha": "a" * 40,
                "compose_version": "5.6.1",
                "stages": dict.fromkeys(
                    (
                        "startup",
                        "initial",
                        "pdf-ocr",
                        "restart",
                        "pdf-ocr-rollback",
                        "backup",
                        "restore",
                    ),
                    0.5,
                ),
                "image_ids": {
                    name: "sha256:" + digit * 64
                    for name, digit in zip(
                        ("api", "postgres", "console", "pdf-ocr"), "abcd", strict=True
                    )
                },
                "services": [
                    "api",
                    "console",
                    "migrate",
                    "postgres",
                    "worker",
                    "pdf-ocr",
                ],
                "with_pdf_ocr": True,
                "pdf_ocr_checks": checks,
                "pdf_ocr_rollback": {
                    "git_sha": "1" * 40,
                    "image_id": "sha256:" + "e" * 64,
                },
            }
        )
    )
    (public / "index.html").write_text("<!doctype html>")
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/check_management_reports.py"),
            "--suite",
            "deployment",
            "--require-pdf-ocr",
            "--report",
            str(report),
        ],
        capture_output=True,
        check=False,
    )
    assert result.returncode == (0 if missing is None else 1), result.stderr
