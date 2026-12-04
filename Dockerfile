# RAGAnchor API / worker image (same artifact; different command).
FROM python:3.12-slim-bookworm AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /bin/

WORKDIR /app

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
COPY alembic.ini ./
COPY alembic ./alembic
COPY fixtures ./fixtures

RUN uv sync --frozen --no-dev \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

# Default: API. Compose overrides command for the worker service.
CMD ["uvicorn", "rag_anchor.app:app", "--host", "0.0.0.0", "--port", "8000"]
