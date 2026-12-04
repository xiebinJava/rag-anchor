"""Prepare query rewrites for an isolated Kubernetes shadow replay."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import TypedDict, cast

from rag_anchor.evaluation.shadow_query_terms import rewrite_kubernetes_retrieval_query


class FrozenCase(TypedDict):
    case_id: str
    explicit_parts: list[str]


class FrozenPlan(TypedDict):
    case_id: str
    queries: list[str]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case_fixture", type=Path)
    parser.add_argument(
        "plans", type=Path, help="Frozen baseline plans in JSONL format"
    )
    args = parser.parse_args()

    cases = cast(list[FrozenCase], json.loads(args.case_fixture.read_text())["cases"])
    plans = [
        cast(FrozenPlan, json.loads(line))
        for line in args.plans.read_text().splitlines()
    ]
    by_case = {case["case_id"]: case for case in cases}
    plan_ids = {plan["case_id"] for plan in plans}
    if (
        len(by_case) != len(cases)
        or len(plans) != len(plan_ids)
        or by_case.keys() != plan_ids
    ):
        parser.error("The case fixture and plans must cover the same unique case IDs")

    for plan in plans:
        queries = by_case[plan["case_id"]]["explicit_parts"] or plan["queries"]
        if len(queries) not in (0, 2):
            parser.error(f"Expected zero or two queries for {plan['case_id']}")
        normalized = [rewrite_kubernetes_retrieval_query(query) for query in queries]
        print(json.dumps({**plan, "queries": normalized}, ensure_ascii=False))


if __name__ == "__main__":
    main()
