"""Log redaction helpers shared by API, jobs, and sync paths."""

from __future__ import annotations

import logging
import re
from typing import Any, cast

# Broad patterns for tokens, bearer headers, passwords, DSNs, and long blobs.
_SENSITIVE_PATTERN = re.compile(
    r"(?i)"
    r"(authorization\s*[:=]\s*bearer\s+\S+)"
    r"|(bearer\s+\S+)"
    r"|(password\s*[:=]\s*\S+)"
    r"|(pwd\s*[:=]\s*\S+)"
    r"|(token\s*[:=]\s*\S+)"
    r"|(api[_-]?key\s*[:=]\s*\S+)"
    r"|(secret\s*[:=]\s*\S+)"
    r"|(postgresql(\+\w+)?://\S+)"
    r"|(postgres://\S+)"
    r"|(\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b)"
)

_LONG_CONTENT_PATTERN = re.compile(r"(?i)(content|body|question)\s*[:=]\s*.{200,}")


def redact_text(value: str, *, limit: int = 500) -> str:
    """Return a log-safe copy of ``value`` with secrets and long blobs masked."""

    cleaned = _SENSITIVE_PATTERN.sub("<redacted>", value)
    cleaned = _LONG_CONTENT_PATTERN.sub(r"\1=<redacted-long>", cleaned)
    if len(cleaned) > limit:
        return f"{cleaned[: limit - 3]}..."
    return cleaned


def redact_mapping(data: dict[str, Any] | None) -> dict[str, Any]:
    """Shallow-redact string values in a mapping used for structured extras."""

    if not data:
        return {}
    out: dict[str, Any] = {}
    for key, value in data.items():
        key_l = str(key).lower()
        if key_l in {
            "password",
            "token",
            "authorization",
            "api_key",
            "secret",
            "database_url",
            "dsn",
            "content",
            "question",
        }:
            out[key] = "<redacted>"
            continue
        if isinstance(value, str):
            out[key] = redact_text(value)
        else:
            out[key] = value
    return out


def _redact_exc_info(exc_info: Any) -> Any:
    """Best-effort redaction of exception args that may embed DSNs/secrets."""

    if not exc_info or exc_info is True or not isinstance(exc_info, tuple):
        return exc_info
    info: tuple[Any, ...] = cast(tuple[Any, ...], exc_info)
    if len(info) != 3 or info[0] is None or info[1] is None:
        return cast(Any, exc_info)
    exc_type: Any = info[0]
    exc: Any = info[1]
    tb: Any = info[2]
    try:
        # Mutate args when they are strings carrying connection material.
        args = getattr(exc, "args", ())
        if args:
            redacted_args = tuple(
                redact_text(arg) if isinstance(arg, str) else arg for arg in args
            )
            if redacted_args != args:
                exc.args = redacted_args
        message = str(exc)
        if message and message != redact_text(message):
            # Fall back to a redacted message when args cannot express it alone.
            try:
                exc.args = (redact_text(message),)
            except Exception:  # noqa: BLE001 - never break logging
                pass
    except Exception:  # noqa: BLE001 - never break logging on redaction failure
        return cast(Any, exc_info)
    return cast(Any, (exc_type, exc, tb))


class RedactionFilter(logging.Filter):
    """Logging filter that redacts secrets from message, extras, and stacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = redact_mapping(dict(record.args))
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    redact_text(arg) if isinstance(arg, str) else arg
                    for arg in record.args
                )
        for attr in ("token", "password", "authorization", "database_url", "content"):
            if hasattr(record, attr):
                setattr(record, attr, "<redacted>")
        if record.exc_info:
            record.exc_info = _redact_exc_info(record.exc_info)  # type: ignore[assignment]
        # logger.exception may already have formatted the stack into exc_text.
        if isinstance(getattr(record, "exc_text", None), str) and record.exc_text:
            record.exc_text = redact_text(record.exc_text, limit=4000)
        if isinstance(getattr(record, "stack_info", None), str) and record.stack_info:
            record.stack_info = redact_text(record.stack_info, limit=4000)
        return True


def _handler_has_redaction(handler: logging.Handler) -> bool:
    return any(isinstance(item, RedactionFilter) for item in handler.filters)


def install_redaction_filter(logger: logging.Logger | None = None) -> RedactionFilter:
    """Attach a :class:`RedactionFilter` so child loggers are covered.

    Python does not apply a parent logger's filters to records created by child
    loggers. Attaching the filter to handlers (and walking existing loggers)
    ensures redaction still runs when ``rag_anchor.*`` loggers propagate or
    have their own handlers.
    """

    target = logger or logging.getLogger()
    filt = RedactionFilter()

    def _attach_to_handlers(log: logging.Logger) -> None:
        for handler in log.handlers:
            if not _handler_has_redaction(handler):
                handler.addFilter(filt)

    _attach_to_handlers(target)
    # Walk already-created loggers (children may have their own handlers).
    manager = logging.Logger.manager
    for name in list(manager.loggerDict):
        existing = logging.getLogger(name)
        _attach_to_handlers(existing)

    # Keep a logger-level filter as a belt-and-suspenders for the target itself.
    if not any(isinstance(item, RedactionFilter) for item in target.filters):
        target.addFilter(filt)
    return filt
