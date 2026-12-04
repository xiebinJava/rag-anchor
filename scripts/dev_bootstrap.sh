#!/usr/bin/env bash
# Local demo bootstrap: Postgres -> migrate -> ingest fixtures -> publish index.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ ! -f .env ]]; then
  cp .env.example .env
  echo "created .env from .env.example"
fi

set -a
# shellcheck disable=SC1091
source .env
set +a

echo "==> starting postgres"
docker compose -f docker-compose.yml -f docker-compose.dev.yml \
  up -d --wait --wait-timeout 120 postgres

echo "==> alembic upgrade head"
uv run alembic upgrade head

if [[ "${RAG_ANCHOR_RESET_KB:-0}" == "1" ]]; then
  echo "==> resetting knowledge tables (RAG_ANCHOR_RESET_KB=1)"
  uv run python - <<'PY'
from sqlalchemy import text
from rag_anchor.config import get_settings
from rag_anchor.db.bootstrap import ensure_default_knowledge_base
from rag_anchor.db.session import create_engine, create_session_factory

settings = get_settings()
factory = create_session_factory(engine=create_engine(settings), settings=settings)
session = factory()
try:
    session.execute(
        text(
            "TRUNCATE chunk_embeddings, chunks, index_versions, "
            "document_revisions, documents RESTART IDENTITY CASCADE"
        )
    )
    session.commit()
    ensure_default_knowledge_base(session, settings)
    session.commit()
    print("knowledge tables truncated")
finally:
    session.close()
PY
fi

echo "==> ingest fixtures/knowledge"
uv run python -m rag_anchor.cli ingest \
  --path ./fixtures/knowledge \
  --knowledge-base default \
  --stage-only

echo "==> publish index"
uv run python -m rag_anchor.cli index --knowledge-base default

echo
echo "Bootstrap done."
echo "Start API + query page:"
echo "  uv run uvicorn rag_anchor.app:app --host 127.0.0.1 --port 8000 --reload"
echo "Then open http://127.0.0.1:8000/"
echo
echo "Tip: if index fails with inconsistent chunk_config_hash, re-run with:"
echo "  RAG_ANCHOR_RESET_KB=1 bash scripts/dev_bootstrap.sh"
