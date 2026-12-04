"""Regression checks for the private release-quality runner."""

import json
import runpy
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
CORPUS = "b" * 64
MODEL = "c" * 64
SUPPORTED = "The default quota is 25%."
UNSUPPORTED = "The last run result is unavailable in the source."


@pytest.fixture
def runner() -> dict[str, Any]:
    return runpy.run_path(str(ROOT / "scripts/run_release_quality.py"))


def case_input() -> dict[str, object]:
    return {
        "id": "partial-fixture",
        "library_id": "library",
        "index_id": "index",
        "corpus_digest": CORPUS,
        "model_config_digest": MODEL,
        "question": "What is the default quota and what happened during the last run?",
        "outcome": "partial",
        "required_chunks": [["quota"]],
        "approved_partial_answers": [
            {
                "supported": "The default quota is 25%.",
                "unsupported": "The last run result is unavailable in the source.",
            }
        ],
    }


@pytest.mark.parametrize(
    ("answer", "proof_model", "errors"),
    [
        (
            SUPPORTED + "\n\n" + UNSUPPORTED,
            MODEL,
            [],
        ),
        (
            "The default quota is 25% with no override. "
            "The last run added 3 instances.",
            MODEL,
            ["partial_answer_needs_review"],
        ),
        (
            f"{SUPPORTED} {UNSUPPORTED} The last run added 3 instances.",
            MODEL,
            ["partial_answer_needs_review"],
        ),
        (
            f"{SUPPORTED} {UNSUPPORTED}",
            "d" * 64,
            ["query_snapshot_mismatch"],
        ),
    ],
)
def test_release_gate_matches_reviewed_clauses_and_runtime_proof(
    runner: dict[str, Any], answer: str, proof_model: str, errors: list[str]
) -> None:
    case = runner["Case"].model_validate(case_input())

    def respond(request: httpx.Request) -> httpx.Response:
        headers: dict[str, str] = {}
        if request.url.path.endswith("/release-corpus/library"):
            data: dict[str, object] = {
                "index_id": "index",
                "corpus_digest": CORPUS,
                "model_config_digest": MODEL,
            }
        elif request.method == "POST":
            assert request.headers["X-RAG-Anchor-Release-Proof"] == "true"
            headers = {
                "X-RAG-Anchor-Release-Index": "index",
                "X-RAG-Anchor-Release-Corpus": CORPUS,
                "X-RAG-Anchor-Release-Model": proof_model,
            }
            data = {
                "answer": answer,
                "no_answer": False,
                "citations": [
                    {
                        "document_id": "handbook",
                        "title": "Handbook",
                        "source_url": "upload://synthetic",
                        "chunk_id": "quota",
                        "position": 0,
                        "snippet": "The default quota is 25%.",
                    }
                ],
            }
        else:
            assert request.url.path.endswith("/documents/handbook/chunks/quota")
            data = {
                "knowledge_base_id": "library",
                "document_id": "handbook",
                "chunk_id": "quota",
                "revision_id": "revision",
                "position": 0,
            }
        return httpx.Response(200, json={"code": 10000, "data": data}, headers=headers)

    with httpx.Client(
        base_url="http://127.0.0.1:8001", transport=httpx.MockTransport(respond)
    ) as client:
        assert runner["run_case"](client, case)["errors"] == errors


def test_overlapping_evidence_groups_still_require_distinct_citations(
    runner: dict[str, Any],
) -> None:
    distinct = runner["has_distinct_evidence"]
    assert not distinct({"shared"}, [["shared"], ["shared", "other"]])
    assert distinct({"shared", "other"}, [["shared", "other"], ["shared"]])


def test_invalid_credentials_are_never_echoed(
    runner: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schema_version": 2, "cases": [case_input()]}))
    credentials = tmp_path / "credentials.json"
    credentials.write_text(json.dumps({"password": "fake-private-input-marker"}))
    monkeypatch.setattr(
        "sys.argv",
        [
            "release",
            "--base-url",
            "http://127.0.0.1:8001",
            "--manifest",
            str(manifest),
            "--credentials",
            str(credentials),
        ],
    )
    assert runner["main"]() == 2
    result = capsys.readouterr()
    assert "Credential file" in result.err
    assert "fake-private-input-marker" not in result.err + result.out
