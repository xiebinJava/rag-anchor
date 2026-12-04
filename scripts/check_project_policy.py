#!/usr/bin/env python3
"""Deterministic open-source content policy checker for RAGAnchor.

Exits 0 when the scanned tree passes; non-zero when a prohibited pattern is
found. The rule set is intentional and documented — it does not attempt
probabilistic detection of arbitrary private text.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

# ---------------------------------------------------------------------------
# Deterministic rule set (documented). Keep in sync with tests/test_project_policy.py.
# ---------------------------------------------------------------------------

# Organization / product names that must never appear in the public tree.
PROHIBITED_ORG_NAMES: tuple[str, ...] = (
    "ContosoInternalCorp",
    "FabrikamPrivateOrg",
    "NorthwindSecretDivision",
)

# Import / require names that indicate a private SDK leaked into the core.
PROHIBITED_PRIVATE_SDK_IMPORTS: tuple[str, ...] = (
    "contoso_internal_sdk",
    "fabrikam_private_client",
    "northwind_secret_sdk",
)

# Explicit markers that signal real source content was pasted into the repo.
SOURCE_CONTENT_MARKERS: tuple[str, ...] = (
    "RAG_ANCHOR_PRIVATE_SOURCE_CONTENT",
    "BEGIN_PRIVATE_SOURCE_DOCUMENT",
    "END_PRIVATE_SOURCE_DOCUMENT",
)

# Markers that signal a real remote tenant leaked into sync fixtures.
SYNC_TENANT_MARKERS: tuple[str, ...] = (
    "RAG_ANCHOR_REAL_TENANT_SYNC",
    "BEGIN_REAL_TENANT_SYNC_FIXTURE",
)

# Hosts / URL shapes treated as non-example private endpoints.
_PRIVATE_URL_RE = re.compile(
    r"""(?ix)
    (?:
        https?://
        (?:
            [a-z0-9.-]+\.(?:internal|corp|intranet|local)
            | 10\.\d{1,3}\.\d{1,3}\.\d{1,3}
            | 192\.168\.\d{1,3}\.\d{1,3}
            | 172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}
        )
        (?::\d+)?
        (?:/[^\s'\"`]*)?
    )
    """
)

# Credential-shaped values. Placeholders such as "replace-before-start" are OK.
_CREDENTIAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bsk-(?:live|test|proj)-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(
        r"(?i)\bbearer\s+eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"
    ),
    re.compile(
        r"(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?token)\s*[:=]\s*"
        r"['\"]?[A-Za-z0-9_\-/+]{24,}['\"]?"
    ),
    # Require a quoted string literal so bare variable refs (passwordInput) are ignored.
    # Synthetic local/test passwords remain allowlisted.
    re.compile(
        r"(?i)\bpassword\s*[:=]\s*"
        r"['\"](?!replace-before-start\b|changeme\b|rag_anchor_local_dev_only\b|"
        r"example\b|password\b|secret\b|local-admin-pass-\d+\b|local-ops-pass-\d+\b|another-strong-pass\b)"
        r"[A-Za-z0-9_\-!@#$%^&*]{12,}['\"]"
    ),
)

_SKIP_DIR_NAMES = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".pyright",
    ".mypy_cache",
    "node_modules",
    "dist",
    "build",
    ".eggs",
    ".tox",
    ".superpowers",
}

_SKIP_SUFFIXES = {
    ".pyc",
    ".pyo",
    ".so",
    ".dylib",
    ".dll",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".zip",
    ".gz",
    ".tgz",
    ".whl",
    ".egg",
    ".bin",
    ".lock",
}

_TEXT_SUFFIXES = {
    ".py",
    ".md",
    ".txt",
    ".yml",
    ".yaml",
    ".toml",
    ".json",
    ".ini",
    ".cfg",
    ".env",
    ".example",
    ".sh",
    ".rst",
    ".csv",
    ".sql",
    ".html",
    ".css",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
}


@dataclass(frozen=True, slots=True)
class PolicyViolation:
    """One deterministic policy finding."""

    rule: str
    path: str
    detail: str
    line: int | None = None


def _is_example_safe_url(match: str) -> bool:
    lowered = match.lower()
    return any(
        token in lowered
        for token in (
            "example.com",
            "example.org",
            "example.net",
            "localhost",
            "127.0.0.1",
            "0.0.0.0",
        )
    )


def find_violations_in_text(
    text: str, *, path: str = "<memory>"
) -> list[PolicyViolation]:
    """Apply the deterministic rule set to a single text blob."""

    violations: list[PolicyViolation] = []
    lines = text.splitlines() or [text]

    for line_number, line in enumerate(lines, start=1):
        for org in PROHIBITED_ORG_NAMES:
            if org in line:
                violations.append(
                    PolicyViolation(
                        rule="prohibited_org_name",
                        path=path,
                        detail=org,
                        line=line_number,
                    )
                )

        for marker in SOURCE_CONTENT_MARKERS:
            if marker in line:
                violations.append(
                    PolicyViolation(
                        rule="source_content_marker",
                        path=path,
                        detail=marker,
                        line=line_number,
                    )
                )

        for marker in SYNC_TENANT_MARKERS:
            if marker in line:
                violations.append(
                    PolicyViolation(
                        rule="sync_tenant_marker",
                        path=path,
                        detail=marker,
                        line=line_number,
                    )
                )

        for sdk in PROHIBITED_PRIVATE_SDK_IMPORTS:
            import_patterns = (
                rf"\bimport\s+{re.escape(sdk)}\b",
                rf"\bfrom\s+{re.escape(sdk)}\b",
                rf"\brequire\(\s*['\"]{re.escape(sdk)}['\"]\s*\)",
            )
            if any(re.search(pattern, line) for pattern in import_patterns):
                violations.append(
                    PolicyViolation(
                        rule="private_sdk_import",
                        path=path,
                        detail=sdk,
                        line=line_number,
                    )
                )

        for match in _PRIVATE_URL_RE.finditer(line):
            found = match.group(0)
            if _is_example_safe_url(found):
                continue
            violations.append(
                PolicyViolation(
                    rule="private_url",
                    path=path,
                    detail=found,
                    line=line_number,
                )
            )

        for pattern in _CREDENTIAL_PATTERNS:
            cred = pattern.search(line)
            if cred is not None:
                violations.append(
                    PolicyViolation(
                        rule="credential_shaped_value",
                        path=path,
                        detail=cred.group(0)[:80],
                        line=line_number,
                    )
                )

    return violations


def _iter_scan_paths(root: Path) -> list[Path]:
    """Prefer git-visible files; fall back to a filtered filesystem walk."""

    try:
        completed = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root,
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        completed = None

    paths: list[Path] = []
    if completed is not None and completed.stdout:
        for raw in completed.stdout.split(b"\0"):
            if not raw:
                continue
            relative = raw.decode("utf-8", errors="surrogateescape")
            candidate = root / relative
            if candidate.is_file():
                paths.append(candidate)
        return sorted(paths)

    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(part in _SKIP_DIR_NAMES for part in path.parts):
            continue
        paths.append(path)
    return paths


# Meta files that intentionally document / exercise the prohibited tokens.
_POLICY_META_RELATIVE_PATHS = frozenset(
    {
        "scripts/check_project_policy.py",
        "tests/test_project_policy.py",
    }
)


def _should_scan_file(path: Path, *, relative: str | None = None) -> bool:
    if relative is not None and relative in _POLICY_META_RELATIVE_PATHS:
        return False
    if path.suffix.lower() in _SKIP_SUFFIXES:
        return False
    if path.name == "uv.lock":
        return False
    if path.suffix.lower() in _TEXT_SUFFIXES:
        return True
    if path.name in {
        "Dockerfile",
        "Makefile",
        "LICENSE",
        "NOTICE",
        ".gitignore",
        ".env.example",
    }:
        return True
    # Extensionless small text files (e.g. COMMIT_EDITMSG should already be excluded).
    return path.suffix == "" and path.stat().st_size < 100_000


def scan_tree(root: Path) -> list[PolicyViolation]:
    """Scan a repository (or synthetic tree) for policy violations."""

    root = root.resolve()
    violations: list[PolicyViolation] = []
    for path in _iter_scan_paths(root):
        relative = str(path.relative_to(root))
        if not _should_scan_file(path, relative=relative):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        violations.extend(find_violations_in_text(text, path=relative))

        if relative.startswith("fixtures/sync/"):
            for lineno, line in enumerate(text.splitlines(), start=1):
                if (
                    "source_url" not in line
                    and "https://" not in line
                    and "http://" not in line
                ):
                    continue
                if (
                    "fixture://" in line
                    or "example.com" in line
                    or "example.org" in line
                ):
                    continue
                if re.search(r"https?://", line):
                    violations.append(
                        PolicyViolation(
                            path=relative,
                            line=lineno,
                            rule="non_fixture_sync_url",
                            detail=line.strip()[:160],
                        )
                    )
    return violations


def format_violations(violations: list[PolicyViolation]) -> str:
    lines = [
        f"{item.path}:{item.line or 0}: [{item.rule}] {item.detail}"
        for item in violations
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check RAGAnchor open-source content policy (deterministic)."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Repository root to scan (defaults to repo containing this script).",
    )
    args = parser.parse_args(argv)
    root = args.root
    if root is None:
        root = Path(__file__).resolve().parents[1]

    violations = scan_tree(root)
    if violations:
        print("Project policy check FAILED:", file=sys.stderr)
        print(format_violations(violations), file=sys.stderr)
        print(f"\n{len(violations)} violation(s) found.", file=sys.stderr)
        return 1

    print("Project policy check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
