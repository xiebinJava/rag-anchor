"""Error envelope mapping and log redaction."""

from __future__ import annotations

import logging
from typing import Any, NoReturn, Protocol, cast

from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from rag_anchor.api.errors import redacted_exception_summary
from rag_anchor.api.exceptions import IndexNotReadyError
from rag_anchor.app import create_app
from rag_anchor.config import Settings
from rag_anchor.embeddings.indexing import IndexingError
from rag_anchor.rag.query import QueryService


class ResponseLike(Protocol):
    status_code: int

    def json(self) -> Any: ...


class ClientLike(Protocol):
    def post(self, url: str, json: dict[str, Any]) -> ResponseLike: ...


class _SqlAlchemyBoom(SQLAlchemyError):
    def __init__(self) -> None:
        super().__init__(
            "SELECT * FROM chunks WHERE id=:id "
            "(postgresql+psycopg://rag:secret@localhost:5432/rag)"
        )


class _SqlAlchemyQueryService:
    def query(
        self,
        question: str,
        top_k: int = 5,
        *,
        knowledge_base_id: str | None = None,
    ) -> NoReturn:
        del question, top_k, knowledge_base_id
        raise _SqlAlchemyBoom()


def test_redacted_exception_summary_drops_sqlalchemy_detail() -> None:
    summary = redacted_exception_summary(_SqlAlchemyBoom())
    assert summary == "_SqlAlchemyBoom"
    assert "postgresql" not in summary
    assert "secret" not in summary
    assert "SELECT" not in summary


def test_redacted_exception_summary_keeps_safe_domain_message() -> None:
    summary = redacted_exception_summary(
        IndexNotReadyError("knowledge base has no active index")
    )
    assert "IndexNotReadyError" in summary
    assert "no active index" in summary


def test_redacted_exception_summary_strips_dsn_from_domain_message() -> None:
    summary = redacted_exception_summary(
        IndexNotReadyError(
            "failed postgresql+psycopg://rag:secret@localhost/db password=leak"
        )
    )
    assert "secret" not in summary
    assert "postgresql" not in summary
    assert "leak" not in summary
    assert "<redacted>" in summary


def test_redacted_exception_summary_keeps_indexing_error_message() -> None:
    summary = redacted_exception_summary(
        IndexingError("no ready or active revisions to index")
    )
    assert summary == "IndexingError"


def test_redacted_exception_summary_strips_dsn_from_indexing_error() -> None:
    summary = redacted_exception_summary(
        IndexingError("provider failed postgresql+psycopg://rag:secret@localhost/db")
    )
    assert "secret" not in summary
    assert "postgresql" not in summary
    assert summary == "IndexingError"


def test_redacted_exception_summary_does_not_keep_source_text() -> None:
    source_text = "Internal runbook: rotate the emergency credential after midnight."
    summary = redacted_exception_summary(IndexingError(source_text))

    assert source_text not in summary
    assert summary == "IndexingError"


def test_sqlalchemy_error_maps_to_response_envelope(
    caplog: Any,
) -> None:
    settings = Settings(
        database_url="postgresql+psycopg://unused",
        ready_check_ttl_seconds=0,
    )
    app = create_app(
        cast(QueryService, _SqlAlchemyQueryService()),
        settings=settings,
        session_factory=cast(Any, lambda: (_ for _ in ()).throw(RuntimeError("no"))),
    )
    client = cast(ClientLike, TestClient(app))
    with caplog.at_level(logging.ERROR, logger="rag_anchor.api.errors"):
        response = client.post(
            "/api/v1/query",
            json={"question": "Which database does RAGAnchor use?"},
        )
    assert response.status_code == 503
    payload = cast(dict[str, Any], response.json())
    assert payload["code"] == 50301
    assert payload["msg"] == "database_unavailable"
    assert payload["data"] is None
    assert "trace_id" in payload
    # Log must not contain the raw DSN/SQL from the exception.
    joined = " ".join(record.getMessage() for record in caplog.records)
    # structured extras are not always in getMessage; check record.__dict__
    for record in caplog.records:
        text = " ".join(
            str(record.__dict__.get(key, ""))
            for key in (
                "msg",
                "message",
                "exception_summary",
                "exception_message",
                "exception_type",
            )
        )
        assert "secret" not in text
        assert "postgresql+psycopg://rag" not in text
    assert "secret" not in joined
