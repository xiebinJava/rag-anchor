"""Unit tests for the deterministic open-source content policy checker."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_project_policy.py"


def _load_policy_module():
    spec = importlib.util.spec_from_file_location("check_project_policy", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


policy = _load_policy_module()


def test_synthetic_clean_content_passes() -> None:
    text = """
# Synthetic fixture

Use https://example.com/docs and https://example.org/api for public samples.
password=replace-before-start
RAG_ANCHOR_DATABASE_URL=postgresql+psycopg://rag_anchor:rag_anchor_local_dev_only@127.0.0.1:5432/rag_anchor_test
from rag_anchor.embeddings.fake import FakeEmbeddingProvider
"""
    assert policy.find_violations_in_text(text) == []


def test_prohibited_org_name_fails() -> None:
    text = "Owned by ContosoInternalCorp engineering."
    violations = policy.find_violations_in_text(text, path="notes.md")
    assert len(violations) == 1
    assert violations[0].rule == "prohibited_org_name"
    assert violations[0].detail == "ContosoInternalCorp"


def test_non_example_private_url_fails() -> None:
    text = "Docs live at https://wiki.corp.internal/kb/guide"
    violations = policy.find_violations_in_text(text, path="readme.md")
    assert any(item.rule == "private_url" for item in violations)
    assert all("example.com" not in item.detail for item in violations)


def test_example_urls_are_allowed() -> None:
    text = "See https://docs.example.com/path and http://localhost:8000/health"
    assert policy.find_violations_in_text(text) == []


def test_credential_shaped_value_fails() -> None:
    text = "OPENAI_API_KEY=sk-live-abcdefghijklmnopqrstuvwxyz012345"
    violations = policy.find_violations_in_text(text, path=".env")
    assert any(item.rule == "credential_shaped_value" for item in violations)


def test_variable_refs_and_synthetic_test_passwords_are_allowed() -> None:
    text = (
        "const password = passwordInput.value\n"
        'password = "local-admin-pass-1"\n'
        'password = "another-strong-pass"\n'
    )
    assert policy.find_violations_in_text(text) == []


def test_quoted_real_password_credential_fails() -> None:
    text = 'password = "SuperSecretPass99"\n'
    violations = policy.find_violations_in_text(text, path="leak.env")
    assert any(item.rule == "credential_shaped_value" for item in violations)


def test_placeholder_credentials_are_allowed() -> None:
    text = "RAG_ANCHOR_ADMIN_PASSWORD=replace-before-start\npassword=changeme\n"
    assert policy.find_violations_in_text(text) == []


def test_private_sdk_import_fails() -> None:
    text = "from contoso_internal_sdk import Client\n"
    violations = policy.find_violations_in_text(text, path="app.py")
    assert len(violations) == 1
    assert violations[0].rule == "private_sdk_import"
    assert violations[0].detail == "contoso_internal_sdk"


def test_source_content_marker_fails() -> None:
    text = "RAG_ANCHOR_PRIVATE_SOURCE_CONTENT\nsecret wiki body\n"
    violations = policy.find_violations_in_text(text, path="leak.md")
    assert any(item.rule == "source_content_marker" for item in violations)


def test_scan_tree_detects_failing_file(tmp_path: Path) -> None:
    (tmp_path / "ok.py").write_text("print('hello')\n", encoding="utf-8")
    bad = tmp_path / "bad.md"
    bad.write_text("Contact FabrikamPrivateOrg immediately.\n", encoding="utf-8")
    # Initialize a tiny git repo so the scanner prefers git ls-files.
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)

    violations = policy.scan_tree(tmp_path)
    assert any(
        item.rule == "prohibited_org_name" and item.path.endswith("bad.md")
        for item in violations
    )


def test_scan_tree_passes_for_clean_synthetic_repo(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text(
        "Public sample using https://example.com/\n", encoding="utf-8"
    )
    (tmp_path / "main.py").write_text("print(42)\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)

    assert policy.scan_tree(tmp_path) == []


def test_cli_exits_nonzero_on_violation(tmp_path: Path) -> None:
    (tmp_path / "leak.py").write_text("import northwind_secret_sdk\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)

    completed = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode != 0
    assert "private_sdk_import" in completed.stderr


def test_cli_exits_zero_on_clean_tree(tmp_path: Path) -> None:
    (tmp_path / "ok.txt").write_text("synthetic only\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)

    completed = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0
    assert "passed" in completed.stdout.lower()


def test_sync_tenant_marker_fails() -> None:
    text = "RAG_ANCHOR_REAL_TENANT_SYNC leaked into fixture\n"
    violations = policy.find_violations_in_text(text, path="fixtures/sync/x.json")
    assert any(item.rule == "sync_tenant_marker" for item in violations)


def test_local_ops_passwords_are_allowed() -> None:
    text = 'password = "local-ops-pass-1"\n'
    assert policy.find_violations_in_text(text) == []


def test_scan_tree_rejects_http_url_in_sync_fixtures(tmp_path: Path) -> None:
    sync_dir = tmp_path / "fixtures" / "sync" / "evil"
    sync_dir.mkdir(parents=True)
    (sync_dir / "manifest.json").write_text(
        '{"source_url": "https://wiki.acme.internal/page"}\n',
        encoding="utf-8",
    )
    (tmp_path / "ok.txt").write_text("synthetic\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    violations = policy.scan_tree(tmp_path)
    assert any(item.rule == "non_fixture_sync_url" for item in violations)


def test_scan_tree_allows_fixture_scheme_in_sync_fixtures(tmp_path: Path) -> None:
    sync_dir = tmp_path / "fixtures" / "sync" / "demo"
    sync_dir.mkdir(parents=True)
    (sync_dir / "manifest.json").write_text(
        '{"source_url": "fixture://demo-space/alpha.md"}\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    assert policy.scan_tree(tmp_path) == []
