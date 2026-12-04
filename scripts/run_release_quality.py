"""Replay a private, pre-reviewed regression manifest against a local release."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from math import ceil
from pathlib import Path
from time import perf_counter
from typing import Annotated, Literal, Self, cast
from urllib.parse import quote, urlsplit

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from rag_anchor.api.query import ConsoleQueryData
from rag_anchor.api.release_quality import (
    ANSWER_IDENTITY_HEADER,
    CORPUS_HEADER,
    INDEX_HEADER,
    MODEL_HEADER,
    PROOF_HEADER,
    ReleaseCorpusData,
)
from rag_anchor.fingerprints import canonical_digest
from rag_anchor.rag.document_scope import DocumentScope

Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
AnswerClause = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)
]


class ApprovedPartialAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    supported: AnswerClause
    unsupported: AnswerClause

    def text(self) -> str:
        return normalize_space(self.supported + " " + self.unsupported)


def normalize_space(text: str) -> str:
    return " ".join(text.split())


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,80}$")]
    library_id: str
    index_id: str
    corpus_digest: Digest
    model_config_digest: Digest
    answer_model_fingerprint: Digest | None = None
    question: str = Field(min_length=1, max_length=2000)
    document_ids: DocumentScope | None = None
    outcome: Literal["grounded", "partial", "refusal"]
    required_chunks: list[list[str]] = Field(
        default_factory=list[list[str]], max_length=5
    )
    answer_patterns: list[str] = Field(default_factory=list)
    approved_partial_answers: list[ApprovedPartialAnswer] = Field(
        default_factory=list[ApprovedPartialAnswer], max_length=10
    )
    max_latency_ms: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_expectation(self) -> Self:
        if self.outcome == "refusal":
            if (
                self.required_chunks
                or self.answer_patterns
                or self.approved_partial_answers
            ):
                raise ValueError("a refusal cannot expect evidence or answer text")
        else:
            if not self.required_chunks or not all(self.required_chunks):
                raise ValueError("an answer requires expected evidence")
            if self.outcome == "partial":
                if not self.approved_partial_answers or self.answer_patterns:
                    raise ValueError("partial answers require reviewed clause pairs")
            elif not self.answer_patterns or self.approved_partial_answers:
                raise ValueError("grounded answers require answer patterns")
        for pattern in self.answer_patterns:
            try:
                re.compile(pattern)
            except re.error:
                raise ValueError("invalid answer pattern") from None
        return self


class Suite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[2]
    cases: list[Case] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def verify_suite(self) -> Self:
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("duplicate case ID")
        libraries: dict[str, set[tuple[str, str]]] = defaultdict(set)
        for case in self.cases:
            libraries[case.library_id].add((case.index_id, case.corpus_digest))
        if any(len(values) != 1 for values in libraries.values()):
            raise ValueError("each library must have one pinned corpus for the gate")
        if len({case.model_config_digest for case in self.cases}) != 1:
            raise ValueError("the gate requires one model configuration")
        if (
            len(
                {
                    case.answer_model_fingerprint
                    for case in self.cases
                    if case.answer_model_fingerprint
                }
            )
            > 1
        ):
            raise ValueError("the gate requires one observed answer model identity")
        return self


class Credentials(BaseModel):
    username: str
    password: str


class Envelope(BaseModel):
    code: int
    data: dict[str, object]


class SessionData(BaseModel):
    token: str


class CitationLocation(BaseModel):
    knowledge_base_id: str
    document_id: str
    chunk_id: str
    revision_id: str
    position: int


def read[T: BaseModel](response: httpx.Response, model: type[T]) -> T:
    if not response.is_success:
        raise RuntimeError(f"HTTP {response.status_code}")
    result = Envelope.model_validate_json(response.content)
    if result.code != 10000:
        raise RuntimeError(f"business code {result.code}")
    return model.model_validate(result.data)


def validate_snapshot(client: httpx.Client, case: Case) -> None:
    library = quote(case.library_id, safe="")
    current = read(
        client.get(f"/api/v1/admin/query/release-corpus/{library}"), ReleaseCorpusData
    )
    if (current.index_id, current.corpus_digest, current.model_config_digest) != (
        case.index_id,
        case.corpus_digest,
        case.model_config_digest,
    ):
        raise RuntimeError("release snapshot changed")


def has_distinct_evidence(citations: set[str], groups: list[list[str]]) -> bool:
    if not groups:
        return True
    return any(
        has_distinct_evidence(citations - {chunk}, groups[1:])
        for chunk in citations.intersection(groups[0])
    )


def run_case(client: httpx.Client, case: Case) -> dict[str, object]:
    validate_snapshot(client, case)
    request: dict[str, object] = {
        "knowledge_base_id": case.library_id,
        "question": case.question,
        "top_k": 5,
    }
    route = "/api/v1/admin/query"
    if case.document_ids:
        route += "/scoped"
        request["document_ids"] = case.document_ids
    started = perf_counter()
    response = client.post(route, json=request, headers={PROOF_HEADER: "true"})
    answer = read(response, ConsoleQueryData)
    latency = round((perf_counter() - started) * 1000, 2)
    validate_snapshot(client, case)
    errors: list[str] = []
    observed_identity = response.headers.get(ANSWER_IDENTITY_HEADER)
    if (
        response.headers.get(INDEX_HEADER),
        response.headers.get(CORPUS_HEADER),
        response.headers.get(MODEL_HEADER),
    ) != (case.index_id, case.corpus_digest, case.model_config_digest):
        errors.append("query_snapshot_mismatch")
    if (
        case.answer_model_fingerprint is not None
        and observed_identity != case.answer_model_fingerprint
    ):
        errors.append("answer_model_identity_mismatch")
    if case.max_latency_ms is not None and latency > case.max_latency_ms:
        errors.append("latency_budget")
    no_answer = case.outcome == "refusal"
    if answer.no_answer != no_answer:
        errors.append("answer_disposition")
    if no_answer:
        if answer.citations or answer.answer:
            errors.append("refusal_contains_content")
    else:
        citations = {item.chunk_id for item in answer.citations}
        if not has_distinct_evidence(citations, case.required_chunks):
            errors.append("missing_direct_citation")
        if case.outcome == "partial":
            approved = {item.text() for item in case.approved_partial_answers}
            if normalize_space(answer.answer or "") not in approved:
                errors.append("partial_answer_needs_review")
        elif not all(
            re.search(pattern, answer.answer or "", re.IGNORECASE | re.DOTALL)
            for pattern in case.answer_patterns
        ):
            errors.append("answer_content")
    library = quote(case.library_id, safe="")
    for citation in answer.citations:
        if (
            case.document_ids is not None
            and citation.document_id not in case.document_ids
        ):
            errors.append("citation_outside_scope")
            break
        document = quote(citation.document_id, safe="")
        chunk = quote(citation.chunk_id, safe="")
        location = read(
            client.get(
                f"/api/v1/admin/knowledge-bases/{library}/documents/{document}/chunks/{chunk}"
            ),
            CitationLocation,
        )
        if (
            location.knowledge_base_id != case.library_id
            or location.document_id != citation.document_id
            or location.chunk_id != citation.chunk_id
            or location.position != citation.position
        ):
            errors.append("citation_location")
            break
    return {
        "case": case.id,
        "scope": "selected" if case.document_ids else "whole",
        "latency_ms": latency,
        "citations": len(answer.citations),
        "no_answer": answer.no_answer,
        "answer_identity_verified": case.answer_model_fingerprint is not None
        and observed_identity == case.answer_model_fingerprint,
        "errors": errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--credentials", type=Path, required=True)
    args = parser.parse_args()
    base_url = cast(str, args.base_url)
    try:
        origin = urlsplit(base_url)
        port = origin.port
    except ValueError:
        parser.error("use an isolated HTTP loopback origin")
    if (
        origin.hostname not in {"127.0.0.1", "::1"}
        or origin.scheme != "http"
        or not port
        or origin.path not in {"", "/"}
        or origin.query
        or origin.fragment
        or origin.username is not None
    ):
        parser.error("use an isolated HTTP loopback origin")
    try:
        suite = Suite.model_validate_json(args.manifest.read_bytes())
    except (OSError, ValidationError):
        print("Release manifest is unreadable or failed validation.", file=sys.stderr)
        return 2
    try:
        auth = Credentials.model_validate_json(args.credentials.read_bytes())
    except (OSError, ValidationError):
        print("Credential file is unreadable or failed validation.", file=sys.stderr)
        return 2
    results: list[dict[str, object]] = []
    with httpx.Client(base_url=base_url, timeout=115, trust_env=False) as client:
        try:
            session = read(
                client.post("/api/v1/auth/login", json=auth.model_dump()), SessionData
            )
        except (httpx.HTTPError, RuntimeError, ValidationError):
            print(
                "Could not authenticate to the isolated release API.", file=sys.stderr
            )
            return 2
        client.headers["Authorization"] = f"Bearer {session.token}"
        logout_failed = False
        try:
            for case in suite.cases:
                try:
                    results.append(run_case(client, case))
                except (httpx.HTTPError, RuntimeError, ValueError):
                    results.append(
                        {
                            "case": case.id,
                            "scope": "selected" if case.document_ids else "whole",
                            "errors": ["request_or_snapshot_failed"],
                        }
                    )
        finally:
            try:
                logout = client.post("/api/v1/auth/logout")
                logout.raise_for_status()
            except httpx.HTTPError:
                logout_failed = True
        if logout_failed:
            print("Could not close the isolated release session.", file=sys.stderr)
            return 2
    timings = sorted(
        value for row in results if isinstance(value := row.get("latency_ms"), float)
    )
    print(
        json.dumps(
            {
                "passed": all(not row["errors"] for row in results),
                "manifest_digest": canonical_digest(suite.model_dump(mode="json")),
                "model_config_digest": suite.cases[0].model_config_digest,
                "latency_samples": len(timings),
                "p95_ms": timings[ceil(len(timings) * 0.95) - 1] if timings else None,
                "cases": results,
            },
            indent=2,
        )
    )
    return int(any(bool(row["errors"]) for row in results))


if __name__ == "__main__":
    raise SystemExit(main())
