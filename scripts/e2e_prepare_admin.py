#!/usr/bin/env python3
"""Retired: management acceptance owns its disposable database and administrator."""

import sys


def main() -> int:
    print(
        "Retired. Run: uv run python scripts/run_management_acceptance.py "
        "run --suite live",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
