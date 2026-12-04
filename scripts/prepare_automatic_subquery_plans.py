"""Produce automatic plans for a frozen offline case set, one JSONL row per case."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from rag_anchor.config import get_settings
from rag_anchor.generation.remote import build_answer_transport
from rag_anchor.rag.automatic_subqueries import (
    PLANNER_TIMEOUT_SECONDS,
    AutomaticSubqueryPlanner,
    Vocabulary,
)


class Case(BaseModel):
    case_id: str = Field(min_length=1, max_length=128)
    question: str = Field(min_length=1, max_length=2000)


class Fixture(BaseModel):
    cases: list[Case] = Field(min_length=1, max_length=2000)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument(
        "--vocabulary", choices=("original", "kubernetes-v1"), default="original"
    )
    args = parser.parse_args()
    settings = get_settings()
    if settings.answer_provider != "openai":
        parser.error("The isolated planner requires a configured Responses provider")
    try:
        fixture = Fixture.model_validate_json(args.fixture.read_bytes())
    except (OSError, ValidationError):
        parser.error("Cannot read a valid frozen case fixture")
    if len({case.case_id for case in fixture.cases}) != len(fixture.cases):
        parser.error("Case IDs must be unique")

    transport = build_answer_transport(settings)
    try:
        transport.total_timeout_seconds = min(
            transport.total_timeout_seconds, PLANNER_TIMEOUT_SECONDS
        )
        vocabulary: Vocabulary = (
            "kubernetes-v1" if args.vocabulary == "kubernetes-v1" else "original"
        )
        planner = AutomaticSubqueryPlanner(
            settings.answer_model_key, transport.post_json, vocabulary
        )
        configuration = planner.configuration_key()
        for case in fixture.cases:
            print(
                json.dumps(
                    {
                        "case_id": case.case_id,
                        "configuration": configuration,
                        **asdict(planner.plan(case.question)),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
    finally:
        transport.close()


if __name__ == "__main__":
    main()
