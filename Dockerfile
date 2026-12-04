# RAGAnchor API / worker image (same artifact; different command).
FROM python:3.12-slim-bookworm AS system

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser

FROM system AS base
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /bin/

ARG RAG_ANCHOR_BUILD_SCORING=0
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv,sharing=locked \
    if [ "$RAG_ANCHOR_BUILD_SCORING" = "1" ]; then \
        uv sync --frozen --no-dev --no-install-project --extra scoring; \
    else uv sync --frozen --no-dev --no-install-project; fi

COPY README.md LICENSE ./
COPY src ./src
COPY alembic.ini ./
COPY alembic ./alembic
COPY fixtures ./fixtures

RUN --mount=type=cache,target=/root/.cache/uv,sharing=locked \
    if [ "$RAG_ANCHOR_BUILD_SCORING" = "1" ]; then \
        uv sync --frozen --no-dev --extra scoring; \
    else uv sync --frozen --no-dev; fi \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

# Default: API. Compose overrides command for the worker service.
CMD ["uvicorn", "rag_anchor.app:app", "--host", "0.0.0.0", "--port", "8000"]

FROM system AS pdf-ocr
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ocrmypdf qpdf tesseract-ocr-chi-sim tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -m 0700 -o appuser -g appuser /run/pdf-ocr
COPY --from=base /app /app
COPY --from=base /bin/uv /bin/uvx /bin/
USER appuser
CMD ["python", "-m", "rag_anchor.uploads.ocr_worker"]

FROM base AS runtime
