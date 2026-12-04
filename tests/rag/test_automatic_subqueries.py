"""The automatic planner stays isolated from evidence and distinguishes fallbacks."""

import json
from collections.abc import Mapping

import pytest

from rag_anchor.providers.http_json import HttpJsonTransportError
from rag_anchor.rag.automatic_subqueries import AutomaticSubqueryPlanner

QUESTION = "Deployment 更新完成后旧副本还在运行吗，之前的配置又保存在哪里？"


class PlannerTransport:
    def __init__(self, decision: object) -> None:
        self.decision = decision
        self.requests: list[Mapping[str, object]] = []

    def __call__(self, payload: dict[str, object]) -> dict[str, object]:
        self.requests.append(payload)
        if isinstance(self.decision, Exception):
            raise self.decision
        return {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {"type": "output_text", "text": json.dumps(self.decision)}
                    ],
                }
            ],
        }


def test_only_original_question_is_sent_and_rewrites_are_local() -> None:
    first = "Deployment 上线成功后旧副本还在运行吗？"
    second = "Deployment 之前版本的配置保存在哪里？"
    transport = PlannerTransport({"decision": "split", "queries": [first, second]})
    planner = AutomaticSubqueryPlanner("stub", transport, vocabulary="kubernetes-v1")
    plan = planner.plan(QUESTION)
    assert plan.status == "split"
    assert plan.queries == (
        "Deployment 上线完成状态 旧版本的副本仍在运行吗",
        "Deployment 的修订历史记录：修订版本配置保存在哪里？",
    )
    assert len(transport.requests) == 1
    original_input = transport.requests[0]["input"]
    assert isinstance(original_input, str)
    assert json.loads(original_input) == {"question": QUESTION}
    assert transport.requests[0]["store"] is False


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ({"decision": "direct", "queries": []}, "direct"),
        (
            {"decision": "split", "queries": ["第一问是什么？", "第一问是什么?"]},
            "invalid",
        ),
        ({"decision": "split", "queries": ["只留了一条问题"]}, "invalid"),
        (
            HttpJsonTransportError("timeout", error_type="timeout", retryable=False),
            "timeout",
        ),
    ],
)
def test_bad_or_direct_plans_leave_the_original_lookup_available(
    output: object, expected: str
) -> None:
    transport = PlannerTransport(output)
    plan = AutomaticSubqueryPlanner("stub", transport).plan(QUESTION)
    assert plan.status == expected
    assert plan.queries == ()
    assert len(transport.requests) == 1


def test_explicit_question_and_out_of_range_input_bypass_model() -> None:
    transport = PlannerTransport({"decision": "direct", "queries": []})
    planner = AutomaticSubqueryPlanner("stub", transport)
    assert (
        planner.plan(
            "Deployment 之前版本的配置保存在哪里？它的旧副本何时会停止运行？"
        ).status
        == "ineligible"
    )
    assert planner.plan("它呢？").status == "ineligible"
    assert transport.requests == []
