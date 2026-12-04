#!/usr/bin/env python3
"""Fail closed when a required acceptance report is incomplete."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, cast

Json = dict[str, Any]


def record(value: object) -> Json:
    if not isinstance(value, dict):
        raise ValueError("Invalid report object")
    return cast(Json, value)


def records(value: object) -> list[Json]:
    if not isinstance(value, list):
        raise ValueError("Invalid report collection")
    return [record(item) for item in cast(list[object], value)]


def check_unit(path: Path) -> None:
    value = record(json.loads(path.read_text()))
    if (
        value.get("success") is not True
        or value.get("numFailedTestSuites", 0)
        or value.get("numFailedTests", 0)
    ):
        raise ValueError("Unit report failed")
    required = {
        "src/lib/api/client.test.ts": {"U01", "U02", "U03"},
        "src/features/knowledge-bases/requestErrors.test.ts": {"U04", "U05"},
        "src/features/knowledge-bases/presentation.test.ts": {"U06"},
        "src/features/knowledge-bases/pagination.test.ts": {"U07"},
    }
    observed: dict[str, set[str]] = {}
    for file in records(value.get("testResults")):
        assertions = records(file.get("assertionResults"))
        if not assertions or any(item.get("status") != "passed" for item in assertions):
            raise ValueError("A unit test was absent, skipped or failed")
        name = str(file.get("name", "")).replace("\\", "/")
        tags = {
            tag
            for item in assertions
            for tag in re.findall(r"\bU0[1-7]\b", str(item.get("fullName", "")))
        }
        for suffix in required:
            if name.endswith(suffix):
                observed.setdefault(suffix, set()).update(tags)
    if any(
        not tags.issubset(observed.get(name, set())) for name, tags in required.items()
    ):
        raise ValueError("Required unit tests were not collected")


BACKEND_NAMES = {
    "nondefault": "test_nondefault_config_publishes",
    "changed-default": "test_changed_default_does_not_relabel_old_revision",
    "mixed": "test_mixed_configs_publish_without_reparse",
    "stable": "test_fingerprint_stable_for_order_and_duplicates",
    "failure": "test_failed_build_keeps_previous_active_index",
    "legacy": "test_legacy_and_empty_snapshot_remain_compatible",
}
BACKEND_FILE = "tests/integration/test_management_snapshot_configs.py"
ORIGINAL_REGRESSIONS = {
    ("test_indexing", "test_cancel_checkpoint_runs_before_publish"),
    ("test_embedding_persistence", "test_provider_failure_leaves_prior_active_index"),
    ("test_embedding_persistence", "test_index_persists_embeddings_and_publishes"),
}


EVALUATION_REQUIRED_BACKEND = {
    "test_evaluation_run_does_not_repeat_started_stage",
    "test_evaluation_history_hides_revoked_manifest_document",
    "test_evaluation_pending_job_expires_without_compatible_worker",
}


def check_backend(
    path: Path, case: str | None, *, require_evaluation: bool = False
) -> None:
    if case and case not in {*BACKEND_NAMES, "regression"}:
        raise ValueError("Unknown backend case")
    tree = ET.parse(path)
    rows = list(tree.iter("testcase"))
    if (
        not rows
        or any(
            any(child.tag in {"failure", "error", "skipped"} for child in row)
            for row in rows
        )
        or any(
            int(suite.get("failures", "0"))
            or int(suite.get("errors", "0"))
            or int(suite.get("skipped", "0"))
            for suite in tree.iter("testsuite")
        )
    ):
        raise ValueError("Backend report has absent, skipped or failing tests")
    required = (
        {BACKEND_NAMES[case]}
        if case and case != "regression"
        else set(BACKEND_NAMES.values())
    )
    observed = {
        row.get("name", "").split("[", 1)[0]
        for row in rows
        if row.get("classname", "").endswith("test_management_snapshot_configs")
    }
    if require_evaluation:
        evaluation = {
            row.get("name", "").split("[", 1)[0]
            for row in rows
            if row.get("classname", "").endswith("test_evaluation_runs")
        }
        if not EVALUATION_REQUIRED_BACKEND.issubset(evaluation):
            raise ValueError("Required evaluation backend tests were not collected")
    if not required.issubset(observed):
        raise ValueError("Required backend tests were not collected")
    if not case or case == "regression":
        for module, name in ORIGINAL_REGRESSIONS:
            if not any(
                row.get("classname", "").endswith(module)
                and row.get("name", "") == name
                for row in rows
            ):
                raise ValueError("Original publication regressions were not collected")


REQUIRED_BROWSER_CASES = {
    "contract": {
        "auth-and-navigation.spec.ts": ["C01 anonymous deep link"],
        "batch-documents-contract.spec.ts": [
            "C batch starts explicit revisions",
            "C task group navigation and unconfirmed retry",
        ],
        "batch-upload-contract.spec.ts": ["C batch upload confirms valid previews"],
        "upload-contract.spec.ts": [
            "C02 file reasons",
            "C03 commit expired",
            "C03 commit consumed",
            "C03 commit changed",
            "C03 commit inactive",
            "C03 commit missing",
            "C03 commit uncertain",
            "C03 locally expired previews",
            "C10 binary import resumes",
            "C11 only approved link import",
            "C OCR import reports its phase",
        ],
        "config-and-index-contract.spec.ts": [
            "C04 uncertain config save",
            "C05 unknown rebuild",
        ],
        "documents-and-jobs-contract.spec.ts": [
            "C document row starts a single target job",
            "C06 pagination clamps",
            "C07 task selection keeps filters",
            "C07 failed polling pauses and explicit retry can reach succeeded",
            "C07 failed polling pauses and explicit retry can reach failed",
            "C07 failed polling pauses and explicit retry can reach cancelled",
            "C07 top refresh replaces persisted chunk content",
            "C08 inactive library",
            "C08 refresh-error library",
            "C08 missing library",
            "C08 cross-library document and job",
        ],
        "accessibility-and-layout.spec.ts": ["C09 dialog focus"],
    },
    "live": {
        "management-loop.live.spec.ts": [
            "L01 L02 UI upload",
            "L03 empty default index",
            "L04 a new UI login context",
        ],
        "document-import.live.spec.ts": [
            "L06 binary file publishes and resolves its source import-sample.docx",
            "L06 binary file publishes and resolves its source import-sample.pdf",
            "L06 binary file publishes and resolves its source import-sample.xlsx",
        ],
    },
}


DEPLOYMENT_BROWSER_CASES = {
    "initial": "E02 initial deployed question and citation",
    "restart": "E03 restart keeps the published citation",
    "restore": "E04 restore opens the citation before rebuilding",
    "evaluation": "evaluation deployment smoke",
    "pdf-ocr": "OCR deployed PDFs publish searchable attachments and page citations",
    "pdf-ocr-reload": "OCR attachments and citations survive deployment reload",
}


def browser_results(path: Path) -> tuple[int, set[tuple[str, str]]]:
    value = record(json.loads(path.read_text()))
    if value.get("errors"):
        raise ValueError("Browser report failed")
    observed: set[tuple[str, str]] = set()
    count = 0

    def visit(suites: object) -> None:
        nonlocal count
        for group in records(suites):
            for spec in records(group.get("specs", [])):
                tests = records(spec.get("tests"))
                if not tests:
                    raise ValueError("Browser test was not run")
                for test in tests:
                    results = records(test.get("results"))
                    if (
                        test.get("expectedStatus") != "passed"
                        or len(results) != 1
                        or results[0].get("status") != "passed"
                        or results[0].get("retry", 0) != 0
                        or test.get("status") in {"skipped", "unexpected", "flaky"}
                    ):
                        raise ValueError("Browser test skipped, retried or failed")
                    count += 1
                file = (
                    str(spec.get("file", group.get("file", "")))
                    .replace("\\", "/")
                    .rsplit("/", 1)[-1]
                )
                observed.add((file, str(spec.get("title", ""))))
            visit(group.get("suites", []))

    visit(value.get("suites"))
    return count, observed


def check_deployment_browser(path: Path, phase: str) -> None:
    count, observed = browser_results(path)
    filename = (
        "evaluation.deployment.spec.ts"
        if phase == "evaluation"
        else "pdf-ocr.deployment.spec.ts"
        if phase in {"pdf-ocr", "pdf-ocr-reload"}
        else "release.deployment.spec.ts"
    )
    if count != 1 or observed != {(filename, DEPLOYMENT_BROWSER_CASES[phase])}:
        raise ValueError("Unexpected deployment browser case")


def check_browser(path: Path, suite: str) -> None:
    count, observed = browser_results(path)
    if not count or any(
        not any(
            actual_file == file and title.startswith(prefix)
            for actual_file, title in observed
        )
        for file, prefixes in REQUIRED_BROWSER_CASES[suite].items()
        for prefix in prefixes
    ):
        raise ValueError("Required browser subscenarios were not collected")


def check_deployment_report(
    path: Path,
    expected_sha: str | None,
    *,
    require_evaluation: bool = False,
    require_pdf_ocr: bool = False,
) -> None:
    files = list(path.parent.iterdir())
    if (
        path.name != "summary.json"
        or {file.name for file in files} != {"summary.json", "index.html"}
        or any(file.is_symlink() or not file.is_file() for file in files)
    ):
        raise ValueError("Unexpected deployment artifact")

    value = record(json.loads(path.read_text()))
    if (
        value.get("suite") != "deployment"
        or value.get("stage") != "finished"
        or value.get("result") != "passed"
        or value.get("code") != 0
        or value.get("cleaned") is not True
        or value.get("cleanup_error")
        or value.get("artifact_error")
        or value.get("failed_stage")
    ):
        raise ValueError("Deployment or cleanup failed")

    stages = record(value.get("stages"))
    required = {"startup", "initial", "restart", "backup", "restore"}
    evaluation = value.get("with_evaluation", False)
    if type(evaluation) is not bool or (require_evaluation and not evaluation):
        raise ValueError("Missing evaluation deployment mode")
    pdf_ocr = value.get("with_pdf_ocr", False)
    if type(pdf_ocr) is not bool or (require_pdf_ocr and not pdf_ocr):
        raise ValueError("Missing PDF OCR deployment mode")
    services = {"api", "console", "migrate", "postgres", "worker"}
    if pdf_ocr:
        required.update(("pdf-ocr", "pdf-ocr-rollback"))
        services.add("pdf-ocr")
        if value.get("pdf_ocr_checks") != dict.fromkeys(
            ("initial", "restart", "restore", "reclaimed", "rollback"), "passed"
        ):
            raise ValueError("Missing PDF OCR deployment evidence")
    if evaluation:
        required.add("evaluation")
        services.add("evaluation-worker")
        if value.get("evaluation_browser") != {
            "file": "evaluation.deployment.spec.ts",
            "title": DEPLOYMENT_BROWSER_CASES["evaluation"],
            "status": "passed",
        }:
            raise ValueError(
                "Evaluation deployment did not pass its required browser case"
            )
    if (evaluation or pdf_ocr) and set(value.get("services", ())) != services:
        raise ValueError("Deployment used unexpected services")

    if stages.keys() != required or any(
        type(duration) not in {int, float}
        or not math.isfinite(duration)
        or duration < 0
        for duration in stages.values()
    ):
        raise ValueError("Missing or invalid deployment stage")

    sha = str(value.get("git_sha", ""))
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha):
        raise ValueError("Invalid deployment Git version")
    if expected_sha and (
        sha != expected_sha or value.get("worktree_dirty") is not False
    ):
        raise ValueError("Deployment report does not match the checked-out commit")
    if not value.get("compose_version"):
        raise ValueError("Missing Docker Compose version")
    images = record(value.get("image_ids"))
    expected_images = {"api", "postgres", "console"}
    if pdf_ocr:
        expected_images.add("pdf-ocr")
        if images.get("pdf-ocr") == images.get("api"):
            raise ValueError("OCR container used the API image")
        rollback = record(value.get("pdf_ocr_rollback"))
        if (
            not re.fullmatch(
                r"[a-f0-9]{40}(?:[a-f0-9]{24})?", str(rollback.get("git_sha"))
            )
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", str(rollback.get("image_id")))
            or rollback["image_id"] in images.values()
        ):
            raise ValueError("Missing independent pre-OCR application image evidence")
    if evaluation:
        expected_images.add("evaluation-worker")
        if images.get("evaluation-worker") != images.get("api"):
            raise ValueError("Evaluation Worker used a different image")
    if images.keys() != expected_images or any(
        not re.fullmatch(r"sha256:[a-f0-9]{64}", str(image))
        for image in images.values()
    ):
        raise ValueError("Missing deployment image IDs")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--suite",
        choices=("unit", "backend", "contract", "live", "deployment"),
        required=True,
    )
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--case")
    parser.add_argument("--expected-sha")
    parser.add_argument("--require-evaluation", action="store_true")
    parser.add_argument("--require-pdf-ocr", action="store_true")
    args = parser.parse_args()
    try:
        if args.case and args.suite != "backend":
            raise ValueError("--case is only valid for backend")
        if args.expected_sha and args.suite != "deployment":
            raise ValueError("--expected-sha is only valid for deployment")
        if args.require_evaluation and args.suite not in {"backend", "deployment"}:
            raise ValueError("--require-evaluation requires backend or deployment")
        if args.require_pdf_ocr and args.suite != "deployment":
            raise ValueError("--require-pdf-ocr requires deployment")
        if args.suite == "deployment":
            check_deployment_report(
                args.report,
                args.expected_sha,
                require_evaluation=args.require_evaluation,
                require_pdf_ocr=args.require_pdf_ocr,
            )
        elif args.suite == "unit":
            check_unit(args.report)
        elif args.suite == "backend":
            check_backend(
                args.report, args.case, require_evaluation=args.require_evaluation
            )
        else:
            check_browser(args.report, args.suite)
    except (OSError, ValueError, TypeError, KeyError, ET.ParseError) as exc:
        # Input may contain secrets. Only emit a fixed parser failure category.
        print(type(exc).__name__ + ": acceptance report rejected", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
