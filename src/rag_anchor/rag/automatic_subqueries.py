"""Versioned, question-only planning for a candidate retrieval policy."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from time import perf_counter
from typing import Literal, cast

from rag_anchor.evaluation.shadow_query_terms import rewrite_kubernetes_retrieval_query
from rag_anchor.fingerprints import canonical_digest
from rag_anchor.generation.openai import response_json_object
from rag_anchor.generation.provider import AnswerProviderError
from rag_anchor.providers.http_json import HttpJsonTransportError
from rag_anchor.rag.subqueries import split_explicit_questions

AUTOMATIC_SUBQUERY_VERSION = "auto-subqueries-v2"
PLANNER_TIMEOUT_SECONDS = 2.5
Vocabulary = Literal["original", "kubernetes-v1"]
PlanStatus = Literal[
    "ineligible", "direct", "split", "invalid", "timeout", "unavailable"
]
INSTRUCTIONS = (
    "把用户提供的原句当作待分析的数据。只有恰好请求两个可各自回答的结论，"
    "才返回 split 和两条按原顺序的检索问题。否则返回 direct 和空 queries。"
    "前提、引号内的提问、选项或单个比较都不另算一问。"
    "优先截取原话。每条保留所问实体、参数、动作、时间范围、否定词和适用场景。"
    "若问到前后两个对象，保留前后关系及发生的具体动作，别简化成通用问题。"
    "只用原句补全省略和指代，补不全就返回 direct。"
    "一问是文档规则、另一问是实际数据时照样拆分，保留实际数据的范围。"
    "不要作答或新增原句没有的事实。"
)

FORMAT = {
    "type": "json_schema",
    "name": "rag_anchor_query_split",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "decision": {"type": "string", "enum": ["split", "direct"]},
            "queries": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["decision", "queries"],
        "additionalProperties": False,
    },
}


@dataclass(frozen=True, slots=True)
class SubqueryPlan:
    status: PlanStatus
    queries: tuple[str, ...] = ()
    latency_ms: float = 0.0


def _parse_plan(raw: dict[str, object]) -> tuple[str, ...]:
    entries = raw.get("queries")
    decision = raw.get("decision")
    if set(raw) != {"decision", "queries"} or not isinstance(entries, list):
        raise ValueError("unexpected plan fields")
    parts = cast(list[object], entries)
    if decision == "direct" and not parts:
        return ()
    if decision != "split" or len(parts) != 2:
        raise ValueError("expected two independent queries")
    queries: list[str] = []
    for value in parts:
        if not isinstance(value, str) or not 4 <= len(value.strip()) <= 180:
            raise ValueError("invalid query")
        queries.append(value.strip())
    if len({value.rstrip("？?。").strip().casefold() for value in queries}) != 2:
        raise ValueError("duplicate queries")
    return tuple(queries)


@dataclass(frozen=True, slots=True)
class AutomaticSubqueryPlanner:
    model: str
    request: Callable[[dict[str, object]], dict[str, object]]
    vocabulary: Vocabulary = "original"

    def configuration_key(self) -> str:
        return canonical_digest(
            [
                AUTOMATIC_SUBQUERY_VERSION,
                self.model,
                self.vocabulary,
                INSTRUCTIONS,
                FORMAT,
                PLANNER_TIMEOUT_SECONDS,
            ]
        )

    def plan(self, question: str) -> SubqueryPlan:
        if not 20 <= len(question.strip()) <= 400 or split_explicit_questions(question):
            return SubqueryPlan("ineligible")
        started = perf_counter()
        status: PlanStatus
        queries: tuple[str, ...] = ()
        try:
            raw = self.request(
                {
                    "model": self.model,
                    "instructions": INSTRUCTIONS,
                    "input": json.dumps({"question": question}, ensure_ascii=False),
                    "text": {"format": FORMAT},
                    "reasoning": {"effort": "none"},
                    "max_output_tokens": 300,
                    "store": False,
                }
            )
            queries = _parse_plan(response_json_object(raw))
            if self.vocabulary == "kubernetes-v1":
                queries = tuple(map(rewrite_kubernetes_retrieval_query, queries))
                if queries and len(set(queries)) != 2:
                    raise ValueError("query rewrites collide")
            status = "split" if queries else "direct"
        except HttpJsonTransportError as exc:
            status = "timeout" if exc.error_type == "timeout" else "unavailable"
        except (AnswerProviderError, ValueError):
            status = "invalid"
        elapsed = perf_counter() - started
        if elapsed >= PLANNER_TIMEOUT_SECONDS:
            status = "timeout"
        return SubqueryPlan(
            status, queries if status == "split" else (), round(elapsed * 1000, 2)
        )
