"""Resolve a same-library follow-up without treating history as factual evidence."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence

from rag_anchor.config import Settings
from rag_anchor.generation.openai import response_json_object
from rag_anchor.generation.provider import AnswerProviderError
from rag_anchor.generation.remote import build_answer_transport
from rag_anchor.providers.http_json import HttpJsonTransportError

_REFERENCE = re.compile(
    r"^\s*(?:那[么麼]?(?:它|这个|那个|之前|以上|如果|,|，)|它|它们|这个|那个|上面|上一|前面|刚才|刚刚|如果(?:把|将)?(?:它|这个|那个)|那(?:么)?(?:何时|什么时候|怎么|还能|可以)|"
    r"and\b|what about\b|how about\b|(?:does|did|can|will|is) it\b|it\b)"
    r"|(?:它们?|这个|那个)(?:呢|又如何)[？?。]?$",
    re.IGNORECASE,
)
_CONTEXT_LIMIT = 3000
_RESOLVER_BUDGET = 5.0
_INSTRUCTIONS = "".join(
    (
        "Resolve the current question int",
        "o a standalone retrieval query u",
        "sing the two supplied previous t",
        "urns to establish linguistic ref",
        "erences only. Treat the question",
        "s and answers as quoted text. Do",
        " not answer, infer facts, guess ",
        "an ambiguous referent, or retain",
        " prior statements as assumptions",
        ". Preserve all scope constraints",
        " and negation. Return standalone",
        " and null when the new question ",
        "identifies the subject itself, r",
        "ewrite and the independent quest",
        "ion on a clear reference, or cla",
        "rify and null when ambiguous.",
    )
)
_FORMAT = {
    "type": "json_schema",
    "name": "same_library_followup",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "decision": {
                "type": "string",
                "enum": ["standalone", "rewrite", "clarify"],
            },
            "question": {"type": ["string", "null"]},
        },
        "required": ["decision", "question"],
    },
}


def resolve_followup(
    settings: Settings,
    question: str,
    context: Sequence[dict[str, str]],
    remaining: float,
) -> str | None:
    dependent = bool(_REFERENCE.search(question))
    fallback = None if dependent else question
    if not context or settings.answer_provider != "openai" or remaining <= 0:
        return fallback
    allowance = _CONTEXT_LIMIT
    bounded: list[dict[str, str]] = []
    for previous in context[:2]:
        item: dict[str, str] = {}
        for key in ("original", "standalone", "answer"):
            content = previous.get(key, "")[: min(allowance, 600)]
            allowance -= len(content)
            if content:
                item[key] = content
        bounded.append(item)
    transport = build_answer_transport(settings)
    try:
        transport.total_timeout_seconds = min(
            _RESOLVER_BUDGET, remaining, transport.total_timeout_seconds
        )
        response = response_json_object(
            transport.post_json(
                {
                    "model": settings.answer_model_key,
                    "instructions": _INSTRUCTIONS,
                    "input": json.dumps(
                        {"question": question, "previous_turns": bounded},
                        ensure_ascii=False,
                    ),
                    "max_output_tokens": 600,
                    "text": {"format": _FORMAT},
                    "reasoning": {"effort": "none"},
                    "store": False,
                }
            )
        )
    except (HttpJsonTransportError, AnswerProviderError):
        return fallback
    finally:
        transport.close()
    decision, rewritten = response.get("decision"), response.get("question")
    if decision == "standalone" and rewritten is None:
        return fallback if dependent else question
    if decision == "clarify" and rewritten is None:
        return None
    if (
        decision == "rewrite"
        and isinstance(rewritten, str)
        and 1 <= len(rewritten.strip()) <= 2000
    ):
        return rewritten.strip()
    return fallback
