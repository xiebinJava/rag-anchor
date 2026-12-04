"""Authenticated attestations for an explicitly submitted answer review."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from typing import cast

from pydantic import BaseModel, Field, ValidationError

from rag_anchor.fingerprints import canonical_digest
from rag_anchor.rag.document_scope import DocumentScope
from rag_anchor.rag.models import QueryResult

MAX_RECEIPT = 64 * 1024
MAX_ANSWER = 16000
RECEIPT_TTL = 1800
_KEY = re.compile(r"[A-Za-z0-9_-]{1,40}")


class EvidenceIdentity(BaseModel, frozen=True):
    document_id: str
    revision_id: str
    chunk_id: str


class FeedbackClaims(BaseModel):
    admin_id: str
    trace_id: str
    knowledge_base_id: str
    index_id: str
    result_digest: str
    expires_at: int
    evidence: list[EvidenceIdentity] = Field(max_length=15)
    citations: list[str] = Field(max_length=5)
    document_ids: DocumentScope | None = None
    retrieval_version: str | None
    embedding_model: str | None
    answer_model: str | None

    def to_storage(self) -> dict[str, object]:
        claims = self.model_dump(mode="json")
        if self.document_ids is None:
            claims.pop("document_ids")
            return claims
        # Older readers must not turn a persisted scoped receipt into a global case.
        return {"scoped_v2": claims}

    @classmethod
    def from_storage(cls, payload: dict[str, object]) -> FeedbackClaims:
        scoped = "scoped_v2" in payload
        claims = cls.model_validate(payload["scoped_v2"] if scoped else payload)
        if scoped != (claims.document_ids is not None):
            raise ValueError("stored receipt scope and version do not match")
        return claims


class InvalidFeedbackReceipt(ValueError):
    """The attestation could not be verified."""


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _decode(value: str) -> bytes:
    data = base64.b64decode(
        value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
    )
    if _encode(data) != value:
        raise ValueError("noncanonical encoding")
    return data


def answer_digest(question: str, answer: str | None, no_answer: bool) -> str:
    return canonical_digest([question, answer, no_answer])


@dataclass(frozen=True, slots=True, repr=False)
class FeedbackReceipts:
    keys: dict[str, bytes]
    active_key: str

    @classmethod
    def configured(cls, raw: str, active_key: str) -> FeedbackReceipts | None:
        try:
            supplied: object = json.loads(raw)
            keys: dict[str, bytes] = {}
            if not isinstance(supplied, dict):
                return None
            supplied_keys = cast(dict[object, object], supplied)
            if not 1 <= len(supplied_keys) <= 2:
                return None
            for key, value in supplied_keys.items():
                if not isinstance(key, str) or not isinstance(value, str):
                    return None
                if not _KEY.fullmatch(key):
                    return None
                key_bytes = _decode(value)
                if len(key_bytes) < 32:
                    return None
                keys[key] = key_bytes
        except (ValueError, binascii.Error):
            return None
        return cls(keys, active_key) if active_key in keys else None

    def issue(
        self,
        *,
        admin_id: str,
        trace_id: str,
        knowledge_base_id: str,
        question: str,
        result: QueryResult,
        document_ids: DocumentScope | None = None,
    ) -> str | None:
        if result.index_version_id is None or len(result.answer or "") > MAX_ANSWER:
            return None
        if any(not item.chunk.revision_id for item in result.evidence):
            return None
        evidence = [
            EvidenceIdentity(
                document_id=item.chunk.document_id,
                revision_id=item.chunk.revision_id,
                chunk_id=item.chunk.chunk_id,
            )
            for item in result.evidence
        ]
        return self.attest(
            admin_id=admin_id,
            trace_id=trace_id,
            knowledge_base_id=knowledge_base_id,
            index_id=result.index_version_id,
            evidence=evidence,
            citations=[item.chunk.chunk_id for item in result.cited_chunks],
            digest=answer_digest(question, result.answer, result.no_answer),
            retrieval_version=result.retriever_version,
            embedding_model=result.embedding_model_key,
            answer_model=result.generator_model_key,
            document_ids=document_ids,
        )

    def attest(
        self,
        *,
        admin_id: str,
        trace_id: str,
        knowledge_base_id: str,
        index_id: str,
        digest: str,
        evidence: list[EvidenceIdentity],
        citations: list[str],
        retrieval_version: str | None,
        embedding_model: str | None,
        answer_model: str | None,
        document_ids: DocumentScope | None = None,
    ) -> str | None:
        if len(evidence) > 15 or len(citations) > 5:
            return None
        if not set(citations) <= {item.chunk_id for item in evidence}:
            return None
        if document_ids is not None and not {
            item.document_id for item in evidence
        } <= set(document_ids):
            return None
        claims = FeedbackClaims(
            admin_id=admin_id,
            trace_id=trace_id,
            knowledge_base_id=knowledge_base_id,
            index_id=index_id,
            evidence=evidence,
            citations=citations,
            result_digest=digest,
            expires_at=int(time.time()) + RECEIPT_TTL,
            retrieval_version=retrieval_version,
            embedding_model=embedding_model,
            answer_model=answer_model,
            document_ids=document_ids,
        )
        schema = "v2" if document_ids is not None else "v1"
        unsigned = (
            f"{schema}.{self.active_key}.{_encode(claims.model_dump_json().encode())}"
        )
        signature = hmac.digest(
            self.keys[self.active_key], unsigned.encode(), hashlib.sha256
        )
        receipt = f"{unsigned}.{_encode(signature)}"
        return receipt if len(receipt) <= MAX_RECEIPT else None

    def parse(self, receipt: str) -> FeedbackClaims:
        try:
            if len(receipt) > MAX_RECEIPT:
                raise ValueError("oversize receipt")
            schema, key_id, payload, signature = receipt.split(".")
            if schema not in {"v1", "v2"}:
                raise ValueError("unsupported receipt version")
            unsigned = f"{schema}.{key_id}.{payload}".encode()
            signed = hmac.digest(self.keys[key_id], unsigned, hashlib.sha256)
            if not hmac.compare_digest(signed, _decode(signature)):
                raise ValueError("invalid signature")
            claims = FeedbackClaims.model_validate_json(_decode(payload))
            if (schema == "v2") != (claims.document_ids is not None):
                raise ValueError("receipt scope and version do not match")
        except (ValueError, KeyError, ValidationError, binascii.Error):
            raise InvalidFeedbackReceipt from None
        if claims.expires_at <= time.time():
            raise InvalidFeedbackReceipt
        return claims
