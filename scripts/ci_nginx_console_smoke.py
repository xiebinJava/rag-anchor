#!/usr/bin/env python3
"""Smoke-check the real frontend/Dockerfile nginx image for /console hosting."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

EXPECTED_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; "
    "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
)


def fetch(base: str, path: str) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(base + path, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, {k: v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k: v for k, v in exc.headers.items()}, exc.read()


def header(headers: dict[str, str], name: str) -> str:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return ""


def wait_ready(base: str, path: str = "/console/login", attempts: int = 30) -> None:
    last_error: Exception | None = None
    for _ in range(attempts):
        try:
            status, _, _ = fetch(base, path)
            if status == 200:
                return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        time.sleep(1)
    raise RuntimeError(f"console not ready at {base}{path}: {last_error}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:18080")
    parser.add_argument(
        "--container",
        default="rag-anchor-console-ci",
        help="Docker container name used to discover a built static JS asset",
    )
    args = parser.parse_args()
    base = args.base.rstrip("/")

    wait_ready(base)

    status, headers, body = fetch(base, "/console/login")
    html = body.decode("utf-8", errors="replace")
    assert status == 200, status
    assert '<div id="root"' in html, html[:500]
    csp = header(headers, "Content-Security-Policy")
    assert csp == EXPECTED_CSP, csp
    assert "script-src 'self'" in csp
    assert re.search(r"script-src[^;]*'unsafe-inline'", csp) is None
    assert "unsafe-eval" not in csp
    assert "connect-src 'self'" in csp
    assert header(headers, "X-Content-Type-Options") == "nosniff"
    assert header(headers, "Referrer-Policy") == "no-referrer"

    status, _, body = fetch(base, "/console/static/definitely-missing-task12-asset.js")
    missing_body = body.decode("utf-8", errors="replace")
    assert status == 404, status
    assert (
        re.search(r'<div id="root"|管理员登录|rag-anchor', missing_body, re.I) is None
    ), missing_body[:500]

    listing = subprocess.check_output(
        [
            "docker",
            "exec",
            args.container,
            "sh",
            "-c",
            "ls /usr/share/nginx/html/static/*.js | head -n 1",
        ],
        text=True,
    ).strip()
    assert listing.endswith(".js"), listing
    asset_name = listing.rsplit("/", 1)[-1]
    status, headers, _ = fetch(base, f"/console/static/{asset_name}")
    assert status == 200, (status, asset_name)
    assert header(headers, "Content-Security-Policy") == EXPECTED_CSP

    status, headers, body = fetch(base, "/console/some/spa/path")
    spa_html = body.decode("utf-8", errors="replace")
    assert status == 200, status
    assert '<div id="root"' in spa_html, spa_html[:500]
    assert header(headers, "Content-Security-Policy") == EXPECTED_CSP

    print("frontend-nginx-smoke OK")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as exc:
        print(f"ASSERT FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
