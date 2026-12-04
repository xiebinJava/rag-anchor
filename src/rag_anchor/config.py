"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Literal, cast

from rag_anchor.documents.chunk_config import ChunkConfig
from rag_anchor.evaluation.scoring_config import JudgeSettings
from rag_anchor.sources.cloud_docs import CloudDocsClient, CloudDocsFactory
from rag_anchor.sources.cloud_docs_config import (
    CloudDocsSettings,
    load_cloud_docs_settings,
)

ProviderKind = Literal["fake", "http_json", "openai"]
EmbeddingProviderKind = Literal["fake", "http_json", "openai"]
_EMBEDDING_PROVIDERS: tuple[EmbeddingProviderKind, ...] = (
    "fake",
    "http_json",
    "openai",
)
_ANSWER_PROVIDERS: tuple[ProviderKind, ...] = ("fake", "http_json", "openai")

_DEFAULT_DATABASE_URL = (
    "postgresql+psycopg://rag_anchor:rag_anchor_local_dev_only"
    "@127.0.0.1:5432/rag_anchor_test"
)
_DEFAULT_KNOWLEDGE_BASE_ID = "default"
_DEFAULT_EMBEDDING_PROVIDER: EmbeddingProviderKind = "fake"
_DEFAULT_EMBEDDING_DIMENSIONS = 8
_DEFAULT_EMBEDDING_MODEL_KEY = "fake-hash-v1"
_DEFAULT_EMBEDDING_VERSION = "fake-v1"
_DEFAULT_EMBEDDING_BATCH_SIZE = 32
_DEFAULT_EMBEDDING_REMOTE_BATCH_SIZE = 32
_DEFAULT_EMBEDDING_MAX_RETRIES = 2
_DEFAULT_EMBEDDING_CONNECT_TIMEOUT = 5.0
_DEFAULT_EMBEDDING_READ_TIMEOUT = 30.0
_DEFAULT_EMBEDDING_TOTAL_TIMEOUT = 35.0
_DEFAULT_ANSWER_PROVIDER: ProviderKind = "fake"
_DEFAULT_ANSWER_MODEL_KEY = "fake-answer"
_DEFAULT_ANSWER_VERSION = "fake-answer-v1"
_DEFAULT_ANSWER_CONNECT_TIMEOUT = 5.0
_DEFAULT_ANSWER_READ_TIMEOUT = 30.0
_DEFAULT_ANSWER_TOTAL_TIMEOUT = 35.0
_DEFAULT_READY_CHECK_TTL_SECONDS = 5.0
_DEFAULT_ADMIN_TOKEN_TTL_HOURS = 12.0
_DEFAULT_PREVIEW_MAX_BYTES = 10 * 1024 * 1024  # 10 MiB
_DEFAULT_PREVIEW_TTL_SECONDS = 3600


class ProviderConfigError(ValueError):
    """Raised when provider settings are missing or invalid.

    Construction must fail closed; callers must not fall back to Fake.
    """


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return float(raw)


def _env_optional(name: str) -> str | None:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return None
    return raw


def _env_id_set(name: str) -> frozenset[str]:
    return frozenset(
        clean
        for value in os.environ.get(name, "").split(",")
        if (clean := value.strip())
    )


def _env_required_when_http_json_str(name: str) -> str:
    """Return env value or empty string; never inherit Fake defaults."""

    return os.environ.get(name) or ""


def _env_required_when_http_json_int(name: str) -> int:
    """Return parsed int or 0 when unset; never inherit Fake defaults."""

    raw = os.environ.get(name)
    if raw is None or raw == "":
        return 0
    return int(raw)


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime settings for RAGAnchor."""

    database_url: str
    default_knowledge_base_id: str = _DEFAULT_KNOWLEDGE_BASE_ID
    chunk_size: int = 512
    chunk_overlap: int = 64
    chunk_min_size: int = 80
    chunk_max_size: int = 800
    chunk_strategy: Literal["structure"] = "structure"
    embedding_provider: EmbeddingProviderKind = _DEFAULT_EMBEDDING_PROVIDER
    # Unset metadata defaults are empty/0 so programmatic http_json construction
    # cannot inherit Fake model/version/dims; Fake values are filled in __post_init__.
    embedding_dimensions: int = 0
    embedding_model_key: str = ""
    embedding_version: str = ""
    embedding_batch_size: int = _DEFAULT_EMBEDDING_BATCH_SIZE
    embedding_endpoint: str | None = None
    embedding_token: str | None = None
    embedding_connect_timeout_seconds: float = _DEFAULT_EMBEDDING_CONNECT_TIMEOUT
    embedding_read_timeout_seconds: float = _DEFAULT_EMBEDDING_READ_TIMEOUT
    embedding_total_timeout_seconds: float = _DEFAULT_EMBEDDING_TOTAL_TIMEOUT
    embedding_max_retries: int = _DEFAULT_EMBEDDING_MAX_RETRIES
    embedding_remote_batch_size: int = _DEFAULT_EMBEDDING_REMOTE_BATCH_SIZE
    answer_provider: ProviderKind = _DEFAULT_ANSWER_PROVIDER
    answer_model_key: str = ""
    answer_version: str = ""
    answer_endpoint: str | None = None
    answer_token: str | None = None
    answer_connect_timeout_seconds: float = _DEFAULT_ANSWER_CONNECT_TIMEOUT
    answer_read_timeout_seconds: float = _DEFAULT_ANSWER_READ_TIMEOUT
    answer_total_timeout_seconds: float = _DEFAULT_ANSWER_TOTAL_TIMEOUT
    ready_check_ttl_seconds: float = _DEFAULT_READY_CHECK_TTL_SECONDS
    admin_token_ttl_hours: float = _DEFAULT_ADMIN_TOKEN_TTL_HOURS
    jobs_sync: bool = False
    job_lease_seconds: int = 60
    job_poll_interval_ms: int = 1000
    job_max_attempts: int = 3
    cloud_sync_enabled: bool = False
    ask_conversations_enabled: bool = False
    query_feedback_enabled: bool = False
    query_feedback_signing_keys: str = field(default="", repr=False)
    query_feedback_active_key_id: str = ""
    query_rate_limit_per_minute: int = 30
    query_subquery_pilot_kb_ids: frozenset[str] = frozenset()
    query_subquery_top5_kb_ids: frozenset[str] = frozenset()
    query_auto_split_kb_ids: frozenset[str] = frozenset()
    query_auto_split_kubernetes_kb_ids: frozenset[str] = frozenset()
    query_auto_split_approval: str = ""
    query_auto_split_report: str = ""
    worker_heartbeat_stale_seconds: int = 30
    preview_max_bytes: int = _DEFAULT_PREVIEW_MAX_BYTES
    preview_ttl_seconds: int = _DEFAULT_PREVIEW_TTL_SECONDS
    evaluation_max_cases: int = 100
    evaluation_enabled: bool = False
    ragas_judge: JudgeSettings | None = None
    document_imports_enabled: bool = False
    pdf_ocr_enabled: bool = False
    pdf_ocr_socket: str | None = None
    cloud_docs: CloudDocsSettings | None = None
    cloud_docs_factory: CloudDocsFactory = CloudDocsClient

    def __post_init__(self) -> None:
        """Apply Fake defaults and require explicit remote model metadata."""

        if self.evaluation_max_cases <= 0:
            raise ProviderConfigError(
                "RAG_ANCHOR_EVALUATION_MAX_CASES must be positive"
            )

        if self.embedding_provider == "fake":
            if not self.embedding_model_key:
                object.__setattr__(
                    self, "embedding_model_key", _DEFAULT_EMBEDDING_MODEL_KEY
                )
            if not self.embedding_version:
                object.__setattr__(
                    self, "embedding_version", _DEFAULT_EMBEDDING_VERSION
                )
            if self.embedding_dimensions <= 0:
                object.__setattr__(
                    self, "embedding_dimensions", _DEFAULT_EMBEDDING_DIMENSIONS
                )
        elif self.embedding_provider in ("http_json", "openai"):
            validate_http_json_embedding_settings(self)

        if self.answer_provider == "fake":
            if not self.answer_model_key:
                object.__setattr__(self, "answer_model_key", _DEFAULT_ANSWER_MODEL_KEY)
            if not self.answer_version:
                object.__setattr__(self, "answer_version", _DEFAULT_ANSWER_VERSION)
        elif self.answer_provider in ("http_json", "openai"):
            validate_http_json_answer_settings(self)

    def chunk_config(self) -> ChunkConfig:
        """Build the ChunkConfig implied by these settings."""

        return ChunkConfig(
            target_tokens=self.chunk_size,
            overlap_tokens=self.chunk_overlap,
            min_tokens=self.chunk_min_size,
            max_tokens=self.chunk_max_size,
            strategy=self.chunk_strategy,
        )


def _parse_provider(name: str, default: str, choices: tuple[str, ...]) -> str:
    value = os.environ.get(name) or default
    if value not in choices:
        allowed = " or ".join(repr(choice) for choice in choices)
        raise ProviderConfigError(f"{name}={value!r} is unsupported. Use {allowed}.")
    return value


def _require_positive(name: str, value: float) -> float:
    if value <= 0:
        raise ProviderConfigError(f"{name} must be > 0, got {value}")
    return value


def _require_non_negative_int(name: str, value: int) -> int:
    if value < 0:
        raise ProviderConfigError(f"{name} must be >= 0, got {value}")
    return value


def _validate_http_json_timeouts(
    *,
    connect_name: str,
    connect: float,
    read_name: str,
    read: float,
    total_name: str,
    total: float,
) -> None:
    _require_positive(connect_name, connect)
    _require_positive(read_name, read)
    _require_positive(total_name, total)


def validate_http_json_embedding_settings(settings: Settings) -> None:
    """Require configuration shared by remote HTTP JSON embedding providers."""

    missing: list[str] = []
    if not settings.embedding_endpoint:
        missing.append("RAG_ANCHOR_EMBEDDING_ENDPOINT")
    if not settings.embedding_token:
        missing.append("RAG_ANCHOR_EMBEDDING_TOKEN")
    if not settings.embedding_model_key:
        missing.append("RAG_ANCHOR_EMBEDDING_MODEL_KEY")
    if settings.embedding_dimensions <= 0:
        missing.append("RAG_ANCHOR_EMBEDDING_DIMENSIONS")
    if not settings.embedding_version:
        missing.append("RAG_ANCHOR_EMBEDDING_VERSION")
    if missing:
        raise ProviderConfigError(
            f"{settings.embedding_provider} embedding provider requires: "
            + ", ".join(missing)
        )
    _validate_http_json_timeouts(
        connect_name="RAG_ANCHOR_EMBEDDING_CONNECT_TIMEOUT_SECONDS",
        connect=settings.embedding_connect_timeout_seconds,
        read_name="RAG_ANCHOR_EMBEDDING_READ_TIMEOUT_SECONDS",
        read=settings.embedding_read_timeout_seconds,
        total_name="RAG_ANCHOR_EMBEDDING_TOTAL_TIMEOUT_SECONDS",
        total=settings.embedding_total_timeout_seconds,
    )
    _require_non_negative_int(
        "RAG_ANCHOR_EMBEDDING_MAX_RETRIES", settings.embedding_max_retries
    )
    if settings.embedding_max_retries > 2:
        raise ProviderConfigError(
            "RAG_ANCHOR_EMBEDDING_MAX_RETRIES must be <= 2 in M3.1"
        )
    if settings.embedding_remote_batch_size <= 0:
        raise ProviderConfigError("RAG_ANCHOR_EMBEDDING_REMOTE_BATCH_SIZE must be > 0")


def validate_http_json_answer_settings(settings: Settings) -> None:
    """Require an explicit configuration for HTTP answer providers."""

    missing: list[str] = []
    if not settings.answer_endpoint:
        missing.append("RAG_ANCHOR_ANSWER_ENDPOINT")
    if not settings.answer_token:
        missing.append("RAG_ANCHOR_ANSWER_TOKEN")
    if not settings.answer_model_key:
        missing.append("RAG_ANCHOR_ANSWER_MODEL_KEY")
    if not settings.answer_version:
        missing.append("RAG_ANCHOR_ANSWER_VERSION")
    if missing:
        raise ProviderConfigError(
            f"{settings.answer_provider} answer provider requires: "
            + ", ".join(missing)
        )
    _validate_http_json_timeouts(
        connect_name="RAG_ANCHOR_ANSWER_CONNECT_TIMEOUT_SECONDS",
        connect=settings.answer_connect_timeout_seconds,
        read_name="RAG_ANCHOR_ANSWER_READ_TIMEOUT_SECONDS",
        read=settings.answer_read_timeout_seconds,
        total_name="RAG_ANCHOR_ANSWER_TOTAL_TIMEOUT_SECONDS",
        total=settings.answer_total_timeout_seconds,
    )


def _ragas_judge() -> JudgeSettings | None:
    if os.environ.get("RAG_ANCHOR_RAGAS_ENABLED", "").lower() not in {
        "1",
        "true",
        "yes",
    }:
        return None
    try:
        return JudgeSettings(
            base_url=_env_optional("RAG_ANCHOR_RAGAS_JUDGE_BASE_URL") or "",
            model=_env_optional("RAG_ANCHOR_RAGAS_JUDGE_MODEL") or "",
            version=_env_optional("RAG_ANCHOR_RAGAS_JUDGE_VERSION") or "",
            token=_env_optional("RAG_ANCHOR_RAGAS_JUDGE_TOKEN"),
        )
    except ValueError as exc:
        raise ProviderConfigError(str(exc)) from exc


def get_settings() -> Settings:
    """Load settings from the process environment."""

    strategy = os.environ.get("RAG_ANCHOR_CHUNK_STRATEGY", "structure")
    if strategy != "structure":
        raise ValueError(
            f"RAG_ANCHOR_CHUNK_STRATEGY must be 'structure' in M1; got {strategy!r}"
        )
    embedding_provider = cast(
        EmbeddingProviderKind,
        _parse_provider(
            "RAG_ANCHOR_EMBEDDING_PROVIDER",
            _DEFAULT_EMBEDDING_PROVIDER,
            _EMBEDDING_PROVIDERS,
        ),
    )
    answer_provider = cast(
        ProviderKind,
        _parse_provider(
            "RAG_ANCHOR_ANSWER_PROVIDER",
            _DEFAULT_ANSWER_PROVIDER,
            _ANSWER_PROVIDERS,
        ),
    )
    remote_embedding = embedding_provider != "fake"
    settings = Settings(
        cloud_sync_enabled=os.environ.get("RAG_ANCHOR_CLOUD_SYNC_ENABLED", "").lower()
        in {"1", "true", "yes"},
        ask_conversations_enabled=os.environ.get(
            "RAG_ANCHOR_ASK_CONVERSATIONS_ENABLED", ""
        ).lower()
        in {"1", "true", "yes"},
        query_feedback_enabled=os.environ.get(
            "RAG_ANCHOR_QUERY_FEEDBACK_ENABLED", ""
        ).lower()
        in {"1", "true", "yes"},
        query_feedback_signing_keys=os.environ.get(
            "RAG_ANCHOR_QUERY_FEEDBACK_SIGNING_KEYS", ""
        ),
        query_feedback_active_key_id=os.environ.get(
            "RAG_ANCHOR_QUERY_FEEDBACK_ACTIVE_KEY_ID", ""
        ),
        query_subquery_pilot_kb_ids=_env_id_set(
            "RAG_ANCHOR_QUERY_SUBQUERY_PILOT_KB_IDS"
        ),
        query_subquery_top5_kb_ids=_env_id_set("RAG_ANCHOR_QUERY_SUBQUERY_TOP5_KB_IDS"),
        database_url=os.environ.get("RAG_ANCHOR_DATABASE_URL", _DEFAULT_DATABASE_URL),
        default_knowledge_base_id=os.environ.get(
            "RAG_ANCHOR_DEFAULT_KNOWLEDGE_BASE_ID",
            _DEFAULT_KNOWLEDGE_BASE_ID,
        ),
        chunk_size=_env_int("RAG_ANCHOR_CHUNK_SIZE", 512),
        chunk_overlap=_env_int("RAG_ANCHOR_CHUNK_OVERLAP", 64),
        chunk_min_size=_env_int("RAG_ANCHOR_CHUNK_MIN_SIZE", 80),
        chunk_max_size=_env_int("RAG_ANCHOR_CHUNK_MAX_SIZE", 800),
        chunk_strategy="structure",
        embedding_provider=embedding_provider,
        embedding_dimensions=(
            _env_required_when_http_json_int("RAG_ANCHOR_EMBEDDING_DIMENSIONS")
            if remote_embedding
            else _env_int(
                "RAG_ANCHOR_EMBEDDING_DIMENSIONS", _DEFAULT_EMBEDDING_DIMENSIONS
            )
        ),
        embedding_model_key=(
            _env_required_when_http_json_str("RAG_ANCHOR_EMBEDDING_MODEL_KEY")
            if remote_embedding
            else (
                os.environ.get(
                    "RAG_ANCHOR_EMBEDDING_MODEL_KEY", _DEFAULT_EMBEDDING_MODEL_KEY
                )
                or _DEFAULT_EMBEDDING_MODEL_KEY
            )
        ),
        embedding_version=(
            _env_required_when_http_json_str("RAG_ANCHOR_EMBEDDING_VERSION")
            if remote_embedding
            else (
                os.environ.get(
                    "RAG_ANCHOR_EMBEDDING_VERSION", _DEFAULT_EMBEDDING_VERSION
                )
                or _DEFAULT_EMBEDDING_VERSION
            )
        ),
        embedding_batch_size=_env_int(
            "RAG_ANCHOR_EMBEDDING_BATCH_SIZE", _DEFAULT_EMBEDDING_BATCH_SIZE
        ),
        embedding_endpoint=_env_optional("RAG_ANCHOR_EMBEDDING_ENDPOINT"),
        embedding_token=_env_optional("RAG_ANCHOR_EMBEDDING_TOKEN"),
        embedding_connect_timeout_seconds=_env_float(
            "RAG_ANCHOR_EMBEDDING_CONNECT_TIMEOUT_SECONDS",
            _DEFAULT_EMBEDDING_CONNECT_TIMEOUT,
        ),
        embedding_read_timeout_seconds=_env_float(
            "RAG_ANCHOR_EMBEDDING_READ_TIMEOUT_SECONDS",
            _DEFAULT_EMBEDDING_READ_TIMEOUT,
        ),
        embedding_total_timeout_seconds=_env_float(
            "RAG_ANCHOR_EMBEDDING_TOTAL_TIMEOUT_SECONDS",
            _DEFAULT_EMBEDDING_TOTAL_TIMEOUT,
        ),
        embedding_max_retries=_env_int(
            "RAG_ANCHOR_EMBEDDING_MAX_RETRIES", _DEFAULT_EMBEDDING_MAX_RETRIES
        ),
        embedding_remote_batch_size=_env_int(
            "RAG_ANCHOR_EMBEDDING_REMOTE_BATCH_SIZE",
            _DEFAULT_EMBEDDING_REMOTE_BATCH_SIZE,
        ),
        answer_provider=answer_provider,
        answer_model_key=os.environ.get("RAG_ANCHOR_ANSWER_MODEL_KEY", ""),
        answer_version=os.environ.get("RAG_ANCHOR_ANSWER_VERSION", ""),
        answer_endpoint=_env_optional("RAG_ANCHOR_ANSWER_ENDPOINT"),
        answer_token=_env_optional("RAG_ANCHOR_ANSWER_TOKEN"),
        answer_connect_timeout_seconds=_env_float(
            "RAG_ANCHOR_ANSWER_CONNECT_TIMEOUT_SECONDS",
            _DEFAULT_ANSWER_CONNECT_TIMEOUT,
        ),
        answer_read_timeout_seconds=_env_float(
            "RAG_ANCHOR_ANSWER_READ_TIMEOUT_SECONDS",
            _DEFAULT_ANSWER_READ_TIMEOUT,
        ),
        answer_total_timeout_seconds=_env_float(
            "RAG_ANCHOR_ANSWER_TOTAL_TIMEOUT_SECONDS",
            _DEFAULT_ANSWER_TOTAL_TIMEOUT,
        ),
        ready_check_ttl_seconds=_env_float(
            "RAG_ANCHOR_READY_CHECK_TTL_SECONDS",
            _DEFAULT_READY_CHECK_TTL_SECONDS,
        ),
        admin_token_ttl_hours=_env_float(
            "RAG_ANCHOR_ADMIN_TOKEN_TTL_HOURS",
            _DEFAULT_ADMIN_TOKEN_TTL_HOURS,
        ),
        jobs_sync=os.environ.get("RAG_ANCHOR_JOBS_SYNC", "").lower()
        in {"1", "true", "yes"},
        job_lease_seconds=_env_int("RAG_ANCHOR_JOB_LEASE_SECONDS", 60),
        job_poll_interval_ms=_env_int("RAG_ANCHOR_JOB_POLL_INTERVAL_MS", 1000),
        job_max_attempts=_env_int("RAG_ANCHOR_JOB_MAX_ATTEMPTS", 3),
        query_auto_split_kb_ids=_env_id_set("RAG_ANCHOR_QUERY_AUTO_SPLIT_KB_IDS"),
        query_auto_split_kubernetes_kb_ids=_env_id_set(
            "RAG_ANCHOR_QUERY_AUTO_SPLIT_KUBERNETES_KB_IDS"
        ),
        query_auto_split_approval=os.environ.get(
            "RAG_ANCHOR_QUERY_AUTO_SPLIT_APPROVAL", ""
        ),
        query_auto_split_report=os.environ.get(
            "RAG_ANCHOR_QUERY_AUTO_SPLIT_REPORT", ""
        ),
        query_rate_limit_per_minute=_env_int(
            "RAG_ANCHOR_QUERY_RATE_LIMIT_PER_MINUTE", 30
        ),
        worker_heartbeat_stale_seconds=_env_int(
            "RAG_ANCHOR_WORKER_HEARTBEAT_STALE_SECONDS", 30
        ),
        preview_max_bytes=_env_int(
            "RAG_ANCHOR_PREVIEW_MAX_BYTES", _DEFAULT_PREVIEW_MAX_BYTES
        ),
        preview_ttl_seconds=_env_int(
            "RAG_ANCHOR_PREVIEW_TTL_SECONDS", _DEFAULT_PREVIEW_TTL_SECONDS
        ),
        evaluation_max_cases=_env_int("RAG_ANCHOR_EVALUATION_MAX_CASES", 100),
        evaluation_enabled=os.environ.get("RAG_ANCHOR_EVALUATION_ENABLED", "").lower()
        in {"1", "true", "yes"},
        document_imports_enabled=os.environ.get(
            "RAG_ANCHOR_DOCUMENT_IMPORTS_ENABLED", ""
        ).lower()
        in {"1", "true", "yes"},
        pdf_ocr_enabled=os.environ.get("RAG_ANCHOR_PDF_OCR_ENABLED", "").lower()
        in {"1", "true", "yes"},
        pdf_ocr_socket=_env_optional("RAG_ANCHOR_PDF_OCR_SOCKET"),
        ragas_judge=_ragas_judge(),
        cloud_docs=load_cloud_docs_settings(),
    )
    return settings
