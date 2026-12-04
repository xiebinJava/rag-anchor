"""Unit tests for log redaction helpers."""

from __future__ import annotations

import logging

from httpx import URL

from rag_anchor.observability.logging import (
    RedactionFilter,
    redact_mapping,
    redact_text,
)


def test_redact_text_masks_bearer_and_dsn() -> None:
    raw = (
        "Authorization: Bearer secret-token-value "
        "url=postgresql+psycopg://user:pass@127.0.0.1:5432/db"
    )
    cleaned = redact_text(raw)
    assert "secret-token-value" not in cleaned
    assert "postgresql+psycopg://user:pass" not in cleaned
    assert "<redacted>" in cleaned


def test_redact_mapping_masks_sensitive_keys() -> None:
    cleaned = redact_mapping(
        {
            "token": "abc",
            "password": "pw",
            "trace_id": "keep-me",
            "note": "password=leak",
            "url": URL("https://judge.invalid/private"),
        }
    )
    assert cleaned["token"] == "<redacted>"
    assert cleaned["password"] == "<redacted>"
    assert cleaned["trace_id"] == "keep-me"
    assert "leak" not in cleaned["note"]
    assert cleaned["url"] == "<redacted-url>"


def test_redaction_filter_masks_log_message() -> None:
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="token=super-secret bearer abc",
        args=(),
        exc_info=None,
    )
    assert RedactionFilter().filter(record) is True
    assert "super-secret" not in str(record.msg)


def test_redaction_filter_covers_child_logger_via_handler() -> None:
    """Child loggers must still redact when only handlers carry the filter."""

    from rag_anchor.observability.logging import (
        RedactionFilter,
        install_redaction_filter,
    )

    root = logging.getLogger()
    child = logging.getLogger("rag_anchor.jobs.child_redaction_test")
    stream = logging.StreamHandler()
    previous_handlers = list(root.handlers)
    previous_filters = list(root.filters)
    try:
        root.handlers.clear()
        root.filters.clear()
        root.addHandler(stream)
        install_redaction_filter()
        attached = [
            item
            for handler in root.handlers
            for item in handler.filters
            if isinstance(item, RedactionFilter)
        ]
        assert attached, "expected RedactionFilter on a root handler"
        record = logging.LogRecord(
            name=child.name,
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="Authorization: Bearer child-secret-token",
            args=(),
            exc_info=None,
        )
        assert attached[0].filter(record) is True
        assert "child-secret-token" not in str(record.msg)
        assert "<redacted>" in str(record.msg)
    finally:
        root.handlers.clear()
        root.filters.clear()
        root.handlers.extend(previous_handlers)
        root.filters.extend(previous_filters)


def test_redaction_filter_masks_exc_info_dsn() -> None:
    try:
        raise RuntimeError("boom postgresql+psycopg://user:secret@127.0.0.1:5432/db")
    except RuntimeError:
        import sys

        exc_info = sys.exc_info()
    record = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="job_lease_heartbeat_failed",
        args=(),
        exc_info=exc_info,
    )
    record.exc_text = "Traceback: postgresql+psycopg://user:secret@127.0.0.1:5432/db"
    assert RedactionFilter().filter(record) is True
    assert record.exc_info is not None and record.exc_info[1] is not None
    assert "secret" not in str(record.exc_info[1])
    assert "postgresql+psycopg://user:secret" not in str(record.exc_info[1])
    assert record.exc_text is not None
    assert "secret" not in record.exc_text
    assert "<redacted>" in record.exc_text


def test_redaction_filter_hides_httpx_request_endpoint() -> None:
    address = URL("https://judge-internal.invalid/deployments/synthetic/v1")
    record = logging.getLogger("httpx").makeRecord(
        "httpx",
        logging.INFO,
        "httpx",
        1,
        "HTTP Request: %s %s %s",
        ("POST", address, "HTTP/1.1 200 OK"),
        None,
    )
    assert RedactionFilter().filter(record)
    assert "judge-internal" not in record.getMessage()
    assert "deployments" not in record.getMessage()
    assert "200 OK" in record.getMessage()
