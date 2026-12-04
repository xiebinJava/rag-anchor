#!/usr/bin/env bash
# Bootstrap local KB and start the API with the query page.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

RAG_ANCHOR_RESET_KB="${RAG_ANCHOR_RESET_KB:-0}" bash "$ROOT/scripts/dev_bootstrap.sh"

if [[ ! -f .env ]]; then
  cp .env.example .env
fi
set -a
# shellcheck disable=SC1091
source .env
set +a

echo "==> starting uvicorn on http://127.0.0.1:8000/"
exec uv run uvicorn rag_anchor.app:app --host 127.0.0.1 --port 8000 --reload
