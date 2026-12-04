"""FastAPI application construction and system endpoints."""

from __future__ import annotations

import hmac
import logging
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from rag_anchor.api.admin import (
    PREVIEW_MULTIPART_BODY_OVERHEAD_BYTES,
    create_admin_router,
)
from rag_anchor.api.auth import create_auth_router
from rag_anchor.api.cloud_sync import create_cloud_sync_router
from rag_anchor.api.conversations import create_conversation_router
from rag_anchor.api.errors import register_error_handlers
from rag_anchor.api.evaluation import DATASET_PATH, create_evaluation_router
from rag_anchor.api.evaluation_runs import create_evaluation_run_router
from rag_anchor.api.exceptions import DatabaseUnavailableError, DocumentImportError
from rag_anchor.api.query import create_query_router
from rag_anchor.api.query_feedback import create_feedback_router
from rag_anchor.api.query_pilot import create_query_pilot_router
from rag_anchor.api.response import ResponseResult
from rag_anchor.auth.dependencies import build_require_admin
from rag_anchor.config import Settings, get_settings
from rag_anchor.conversations import Conversations
from rag_anchor.db.bootstrap import ensure_default_knowledge_base
from rag_anchor.db.session import create_engine, create_session_factory
from rag_anchor.evaluation.datasets import EvaluationAccess
from rag_anchor.feedback_receipts import FeedbackReceipts
from rag_anchor.generation.provider import build_answer_generator
from rag_anchor.jobs.executor import InProcessJobExecutor
from rag_anchor.jobs.health import (
    WorkerRole,
    WorkerRoleHealth,
    active_workers,
    role_health,
)
from rag_anchor.observability.logging import install_redaction_filter
from rag_anchor.observability.rate_limit import FixedWindowRateLimiter
from rag_anchor.rag.automatic_pilot import AutomaticPilot
from rag_anchor.rag.db_retrieval import build_default_pg_retriever
from rag_anchor.rag.models import Document
from rag_anchor.rag.query import QueryService
from rag_anchor.rag.readiness import check_readiness
from rag_anchor.rag.source import default_fixture_source
from rag_anchor.sources.cloud_access import require_retrieval_scope
from rag_anchor.sources.cloud_query_guard import CloudQueryGuard

logger = logging.getLogger("rag_anchor.app")

WEB_DIR = Path(__file__).resolve().parent / "web"
CONTENT_SECURITY_POLICY = "default-src 'self'"
WEB_SECURITY_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


class WebSecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach the shared hosted-page security baseline to UI responses."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        response = await call_next(request)
        path = request.url.path
        replacement_lookup = (
            request.method == "GET"
            and path.startswith("/api/v1/admin/knowledge-bases/")
            and path.endswith("/replacement-imports")
        )
        if (
            path.startswith(
                (
                    "/api/v1/admin/evaluation/",
                    "/api/v1/admin/query-feedback",
                    "/api/v1/admin/ask-conversations",
                )
            )
            or path.endswith(
                ("/cloud-sync-schedule", "/cloud-sync-runs", "/query-pilot")
            )
            or replacement_lookup
        ):
            response.headers["Cache-Control"] = "no-store"
        if path in {"/", "/admin", "/ops"} or path.startswith("/assets/"):
            for header, value in WEB_SECURITY_HEADERS.items():
                response.headers.setdefault(header, value)
        return response


class PreviewUploadBodyLimitMiddleware:
    """Reject oversized preview upload bodies at the ASGI receive layer.

    Production **must** terminate uploads behind Nginx / an API gateway with
    ``client_max_body_size`` (see ``deploy/nginx-api-gateway.conf``). This
    middleware is defense-in-depth for direct ``uvicorn`` exposure:

    * Fast-reject when ``Content-Length`` is present and already over limit
      (no body read).
    * Otherwise read ``http.request`` body messages (including chunked
      Transfer-Encoding) up to ``preview_max_bytes`` + multipart overhead,
      return **413** with the validation Envelope once the total would exceed
      that limit — without calling the app — and otherwise replay the buffered
      messages unchanged (including ``more_body`` boundaries).

    Buffering at most the configured limit keeps the check outside FastAPI's
    multipart parser, which would otherwise swallow receive-time errors as 400.
    """

    PREVIEW_UPLOAD_PATH = "/api/v1/admin/document-previews"
    LINK_IMPORT_PATH = "/api/v1/admin/document-imports/link"
    REPLACEMENT_UPLOAD_PATH = re.compile(
        r"/api/v1/admin/knowledge-bases/[^/]+/documents/[^/]+/replacement-imports/?"
    )
    UPLOAD_PATHS = frozenset(
        {
            PREVIEW_UPLOAD_PATH,
            "/api/v1/admin/document-imports/file",
            LINK_IMPORT_PATH,
            DATASET_PATH,
            f"{DATASET_PATH}/validate",
        }
    )

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path")
        upload_version = (
            isinstance(path, str)
            and path.startswith(f"{DATASET_PATH}/")
            and path[len(DATASET_PATH) :].strip("/").split("/")[-1] == "versions"
        )
        replacement_upload = isinstance(
            path, str
        ) and self.REPLACEMENT_UPLOAD_PATH.fullmatch(path)
        if scope.get("method") != "POST" or (
            path not in self.UPLOAD_PATHS
            and not upload_version
            and not replacement_upload
        ):
            await self.app(scope, receive, send)
            return

        limit = 16 * 1024 if path == self.LINK_IMPORT_PATH else self._body_limit(scope)
        content_length = self._content_length(scope)
        if content_length is not None and content_length > limit:
            await self._send_413(send, limit)
            await self._drain(receive)
            return

        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                # Unexpected message type; fail closed rather than forwarding.
                await self._send_413(send, limit)
                return
            chunk = message.get("body", b"") or b""
            if total + len(chunk) > limit:
                await self._send_413(send, limit)
                if message.get("more_body", False):
                    await self._drain(receive)
                return
            total += len(chunk)
            chunks.append(chunk)
            if not message.get("more_body", False):
                break

        replay_index = 0

        async def replay_receive() -> Message:
            nonlocal replay_index
            if replay_index < len(chunks):
                body = chunks[replay_index]
                replay_index += 1
                return {
                    "type": "http.request",
                    "body": body,
                    "more_body": replay_index < len(chunks),
                }
            return await receive()

        await self.app(scope, replay_receive, send)

    @staticmethod
    def _body_limit(scope: Scope) -> int:
        settings = None
        app = scope.get("app")
        if app is not None:
            settings = getattr(getattr(app, "state", None), "settings", None)
        max_file = int(getattr(settings, "preview_max_bytes", 10 * 1024 * 1024))
        return max_file + PREVIEW_MULTIPART_BODY_OVERHEAD_BYTES

    @staticmethod
    def _content_length(scope: Scope) -> int | None:
        headers: list[tuple[bytes, bytes]] = scope.get("headers") or []
        for key, value in headers:
            if key.lower() == b"content-length":
                raw = value.decode("latin-1").strip()
                if not raw:
                    return None
                try:
                    return int(raw)
                except ValueError:
                    return None
        return None

    @staticmethod
    async def _drain(receive: Receive) -> None:
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return
            if not message.get("more_body", False):
                return

    @staticmethod
    async def _send_413(send: Send, limit: int) -> None:
        from rag_anchor.api.errors import (
            CODE_VALIDATION_ERROR,
            ValidationErrorData,
            ValidationIssue,
        )

        envelope = ResponseResult(
            code=CODE_VALIDATION_ERROR,
            msg="request validation failed",
            trace_id=uuid4().hex,
            data=ValidationErrorData(
                errors=[
                    ValidationIssue(
                        loc=["body"],
                        msg=f"request body exceeds max size of {limit} bytes",
                        type="value_error",
                    )
                ]
            ),
        )
        body = envelope.model_dump_json().encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


class HealthData(BaseModel):
    """Payload returned by the health endpoint."""

    status: str


class ReadyData(BaseModel):
    """Payload returned by the readiness endpoint.

    ``worker_status`` / ``dependencies`` are optional extras; clients may ignore
    unknown fields. Worker freshness never flips query readiness to 503.
    """

    status: Literal["ok", "degraded", "not_ready"]
    worker_status: str | None = None
    dependencies: dict[str, Any] | None = None
    worker_roles: dict[WorkerRole, WorkerRoleHealth] | None = None


class _UnusedSource:
    """KnowledgeSource stub when a database retriever is injected."""

    def load_documents(self) -> tuple[Document, ...]:
        return ()


def build_default_query_service(
    *,
    settings: Settings | None = None,
    session_factory: sessionmaker[Session] | None = None,
) -> QueryService:
    """Build the production QueryService (PostgreSQL + pgvector hybrid)."""

    resolved = settings or get_settings()
    retriever = build_default_pg_retriever(
        settings=resolved, session_factory=session_factory
    )
    return QueryService(
        _UnusedSource(),
        retriever=retriever,
        answer_generator=build_answer_generator(resolved),
        default_knowledge_base_id=resolved.default_knowledge_base_id,
        embedding_version=resolved.embedding_version,
        embedding_provider=resolved.embedding_provider,
        embedding_model_key=resolved.embedding_model_key,
        answer_provider=resolved.answer_provider,
        confirm_pilot_snapshot=retriever.confirm_pilot_snapshot,
        confirm_document_scope=retriever.confirm_document_scope,
        confirm_cloud_snapshot=CloudQueryGuard(
            retriever.session_factory, resolved
        ).confirm
        if resolved.cloud_docs is not None
        else None,
    )


def build_fixture_query_service() -> QueryService:
    """Build an in-memory fixture QueryService for tests and evaluation."""

    return QueryService(default_fixture_source())


def _try_ensure_default_knowledge_base(
    session_factory: sessionmaker[Session],
    settings: Settings,
) -> None:
    """Idempotently create the default KB; never fail application startup."""

    try:
        session = session_factory()
    except Exception:  # noqa: BLE001 - offline / misconfigured environments
        logger.warning(
            "default_knowledge_base_bootstrap_skipped",
            extra={"reason": "session_factory_failed"},
        )
        return
    try:
        ensure_default_knowledge_base(session, settings)
        session.commit()
    except Exception:  # noqa: BLE001 - readiness will report the real status
        logger.warning(
            "default_knowledge_base_bootstrap_failed",
            extra={"reason": "ensure_failed"},
            exc_info=False,
        )
        try:
            session.rollback()
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            session.close()
        except Exception:  # noqa: BLE001
            pass


def _ready_extras(
    session_factory: sessionmaker[Session],
    settings: Settings,
) -> tuple[str | None, dict[str, Any] | None]:
    """Best-effort worker/dependency extras for /ready (never raises)."""

    try:
        session = session_factory()
    except Exception:  # noqa: BLE001
        return "unknown", {"database": "unreachable_for_extras"}
    try:
        workers = active_workers(
            session,
            now=datetime.now(UTC),
            stale_seconds=settings.worker_heartbeat_stale_seconds,
        )
        fresh_count = sum(not row.stale for row in workers)
        worker_status = "ok" if fresh_count else "stale" if workers else "no_workers"
        deps: dict[str, Any] = {
            "database": "ok",
            "worker_count": len(workers),
            "worker_roles": role_health(workers),
            "fresh_worker_count": fresh_count,
        }
        return worker_status, deps
    except Exception:  # noqa: BLE001
        return "unknown", {"database": "error"}
    finally:
        try:
            session.close()
        except Exception:  # noqa: BLE001
            pass


def create_app(
    query_service: QueryService | None = None,
    *,
    settings: Settings | None = None,
    session_factory: sessionmaker[Session] | None = None,
) -> FastAPI:
    """Create the RAGAnchor ASGI application.

    The default path uses PostgreSQL + pgvector hybrid retrieval. When no
    active index is published, query and /ready surface readiness errors
    instead of answering from Markdown fixtures. On construction (and again
    during lifespan startup) the configured default knowledge base is created
    idempotently so a migrate-only database does not stay stuck on 40401.
    """

    resolved = settings or get_settings()
    factory = session_factory
    if factory is None:
        factory = create_session_factory(
            engine=create_engine(resolved), settings=resolved
        )

    # Best-effort bootstrap so create_app() alone seeds the default KB when the
    # database is reachable (lifespan covers long-running servers too).
    _try_ensure_default_knowledge_base(factory, resolved)

    @asynccontextmanager
    async def lifespan(_application: FastAPI):
        _try_ensure_default_knowledge_base(factory, resolved)
        yield

    application = FastAPI(title="RAGAnchor", version="0.1.0", lifespan=lifespan)
    install_redaction_filter()
    register_error_handlers(application)
    rate_limiter = FixedWindowRateLimiter(
        limit_per_window=resolved.query_rate_limit_per_minute
    )
    application.state.rate_limiter = rate_limiter
    service = query_service or build_default_query_service(
        settings=resolved, session_factory=factory
    )
    application.state.settings = resolved
    application.state.session_factory = factory
    application.state.query_service = service

    require_admin = build_require_admin(
        factory, token_ttl_hours=resolved.admin_token_ttl_hours
    )
    application.state.require_admin = require_admin
    application.include_router(
        create_auth_router(
            factory,
            token_ttl_hours=resolved.admin_token_ttl_hours,
            require_admin=require_admin,
        )
    )
    job_executor = InProcessJobExecutor(factory, resolved, sync=resolved.jobs_sync)
    application.state.job_executor = job_executor
    application.include_router(
        create_admin_router(require_admin, submit_job=job_executor.submit)
    )

    application.include_router(create_cloud_sync_router(resolved, require_admin))
    application.include_router(create_evaluation_router(require_admin))
    application.include_router(create_evaluation_run_router(require_admin))
    receipts = (
        FeedbackReceipts.configured(
            resolved.query_feedback_signing_keys, resolved.query_feedback_active_key_id
        )
        if resolved.query_feedback_enabled
        else None
    )
    application.include_router(
        create_feedback_router(require_admin, resolved, factory, receipts)
    )

    automatic_pilot = AutomaticPilot(resolved, factory)
    application.include_router(
        create_query_pilot_router(automatic_pilot, require_admin)
    )

    def _authorize_query(kb_id: str, presented_key: str) -> None:
        config = resolved.cloud_docs
        try:
            with factory() as session:
                scope = require_retrieval_scope(session, resolved, kb_id)
                if (
                    scope is not None
                    and config is not None
                    and (
                        not presented_key
                        or not hmac.compare_digest(
                            presented_key.encode(), config.gateway_key.encode()
                        )
                    )
                ):
                    raise DocumentImportError("source_access_revoked", 403)
        except SQLAlchemyError:
            raise DatabaseUnavailableError(
                "database unavailable for query access check"
            ) from None

    application.include_router(
        create_conversation_router(
            Conversations(resolved, factory, service, _authorize_query, receipts),
            require_admin,
            rate_limiter,
        )
    )
    application.include_router(
        create_query_router(
            service,
            lambda: uuid4().hex,
            rate_limiter=rate_limiter,
            require_admin=require_admin,
            feedback_receipts=receipts,
            release_access=EvaluationAccess(factory, resolved)
            if query_service is None
            else None,
            automatic_pilot=automatic_pilot if query_service is None else None,
            authorize_query=_authorize_query
            if query_service is None or resolved.cloud_docs
            else None,
        )
    )

    @application.get(
        "/health",
        response_model=ResponseResult[HealthData],
        tags=["system"],
        summary="Check service health",
        openapi_extra={"security": []},
    )
    def health() -> ResponseResult[HealthData]:
        """Report whether the application process is responding."""

        return ResponseResult(
            code=10000,
            msg="success",
            trace_id=uuid4().hex,
            data=HealthData(status="ok"),
        )

    @application.get(
        "/ready",
        response_model=ResponseResult[ReadyData],
        tags=["system"],
        summary="Check query readiness",
        openapi_extra={"security": []},
        responses={
            404: {
                "model": ResponseResult[ReadyData],
                "description": "Knowledge base not found",
            },
            503: {
                "model": ResponseResult[ReadyData],
                "description": (
                    "Database unavailable (50301), no active index (40901), "
                    "or index integrity failure (50302)"
                ),
            },
        },
    )
    def ready() -> ResponseResult[ReadyData] | JSONResponse:
        """Report whether the default knowledge base can serve queries."""

        result = check_readiness(factory, settings=resolved)
        worker_status, dependencies = _ready_extras(factory, resolved)
        worker_roles = dependencies.pop("worker_roles", None) if dependencies else None
        envelope = ResponseResult(
            code=result.code,
            msg="success" if result.http_status == 200 else result.msg,
            trace_id=uuid4().hex,
            data=ReadyData(
                status=result.status,
                worker_status=worker_status,
                dependencies=dependencies,
                worker_roles=worker_roles,
            ),
        )
        if result.http_status == 200:
            return envelope
        return JSONResponse(
            status_code=result.http_status,
            content=envelope.model_dump(mode="json"),
        )

    @application.get("/", include_in_schema=False)
    def query_ui() -> FileResponse:
        """Serve the minimal hosted query page (M1.5)."""

        return FileResponse(
            WEB_DIR / "index.html",
            media_type="text/html; charset=utf-8",
            headers=dict(WEB_SECURITY_HEADERS),
        )

    @application.get("/admin", include_in_schema=False)
    def admin_ui() -> FileResponse:
        """Serve the minimal hosted admin console (M2)."""

        return FileResponse(
            WEB_DIR / "admin.html",
            media_type="text/html; charset=utf-8",
            headers=dict(WEB_SECURITY_HEADERS),
        )

    @application.get("/ops", include_in_schema=False)
    def ops_ui() -> FileResponse:
        """Serve the read-only ops status page (M3)."""

        return FileResponse(
            WEB_DIR / "ops.html",
            media_type="text/html; charset=utf-8",
            headers=dict(WEB_SECURITY_HEADERS),
        )

    application.add_middleware(WebSecurityHeadersMiddleware)
    application.add_middleware(PreviewUploadBodyLimitMiddleware)
    application.mount(
        "/assets",
        StaticFiles(directory=WEB_DIR),
        name="web_assets",
    )

    return application


app = create_app()
