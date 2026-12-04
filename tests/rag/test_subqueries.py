"""Regression tests for merging ranked evidence in the console pilot."""

import pytest

from rag_anchor.rag.models import Chunk, RetrievedChunk
from rag_anchor.rag.retrieval_models import RetrievalResult
from rag_anchor.rag.subqueries import merge_subquery_results


def _ranked(*chunk_ids: str) -> RetrievalResult:
    candidates = tuple(
        RetrievedChunk(
            Chunk(
                chunk_id=chunk_id,
                document_id="procedure",
                title="Procedure",
                source_url="fixture://procedure",
                text=chunk_id,
                position=rank,
                revision_id="procedure-v1",
            ),
            score=1 / rank,
        )
        for rank, chunk_id in enumerate(chunk_ids, 1)
    )
    return RetrievalResult(
        items=candidates[:5],
        retriever_version="hybrid-test",
        total_candidates=len(candidates),
        no_match=not candidates,
        candidates=candidates,
    )


@pytest.mark.parametrize("top_k", [1, 2, 3, 4, 5])
def test_pilot_keeps_high_ranked_original_evidence_within_the_final_budget(
    top_k: int,
) -> None:
    original = _ranked("overview", "storage-rule", "retry-rule", "overview-tail")
    first = _ranked("storage-rule", "overview", "storage-example")
    second = _ranked(
        "timeout-overview", "timeout-example", "generic-retry", "logger", "retry-rule"
    )

    result = merge_subquery_results(original, [first, second], top_k)
    ids = [hit.chunk.chunk_id for hit in result.items]

    assert len(ids) == len(set(ids)) == top_k
    if top_k == 5:
        assert "retry-rule" in ids
        assert ids[:3] == ["overview", "storage-rule", "retry-rule"]
        assert "timeout-overview" in ids
    assert ids[0] == "overview"


def test_pilot_fills_the_budget_when_original_retrieval_has_fewer_candidates() -> None:
    original = _ranked("shared")
    first = _ranked("shared", "first-head", "first-tail")
    second = _ranked("second-head", "shared", "second-tail")

    result = merge_subquery_results(original, [first, second], top_k=5)

    assert [hit.chunk.chunk_id for hit in result.items] == [
        "shared",
        "second-head",
        "first-head",
        "first-tail",
        "second-tail",
    ]
    assert result.query_count == 3


def test_historical_evaluation_keeps_its_alternating_order() -> None:
    original = _ranked("original-head", "third-lane-next")
    first = _ranked("first-head")
    second = _ranked("second-head")

    result = merge_subquery_results(
        original, [first, second], top_k=3, preserve_original=False
    )

    assert [hit.chunk.chunk_id for hit in result.items] == [
        "first-head",
        "second-head",
        "original-head",
    ]
    assert result.retriever_version == "hybrid-test"


def test_top5_priority_gives_both_subquestions_their_first_two_candidates() -> None:
    original = _ranked("overview", "context", "reference", "overview-tail")
    first = _ranked("first-head", "first-answer")
    second = _ranked("second-head", "second-answer")

    result = merge_subquery_results(
        original, (first, second), top_k=5, prioritize_subquestions=True
    )

    assert [hit.chunk.chunk_id for hit in result.items] == [
        "overview",
        "first-head",
        "second-head",
        "first-answer",
        "second-answer",
    ]
    assert result.query_count == 3
    assert result.retriever_version.endswith("+subqueries-v4")


def test_top5_priority_keeps_original_order_when_the_same_evidence_is_selected() -> (
    None
):
    original = _ranked("overview", "storage-rule", "retry-rule")
    first = _ranked("storage-rule", "overview", "storage-example")
    second = _ranked("timeout-overview", "timeout-example", "retry-rule")

    result = merge_subquery_results(
        original, (first, second), top_k=5, prioritize_subquestions=True
    )

    assert [hit.chunk.chunk_id for hit in result.items] == [
        "overview",
        "storage-rule",
        "retry-rule",
        "timeout-overview",
        "timeout-example",
    ]
    assert result.retriever_version.endswith("+subqueries-v4")
    assert result.total_candidates == len(
        {hit.chunk.chunk_id for hit in result.candidates}
    )


@pytest.mark.parametrize(("top_k", "preserve_original"), [(4, True), (5, False)])
def test_top5_priority_cannot_change_other_query_modes(
    top_k: int, preserve_original: bool
) -> None:
    original = _ranked("overview", "context", "reference")
    auxiliary = (
        _ranked("first-head", "first-tail"),
        _ranked("second-head", "second-tail"),
    )
    expected = merge_subquery_results(
        original, auxiliary, top_k, preserve_original=preserve_original
    )

    result = merge_subquery_results(
        original,
        auxiliary,
        top_k,
        preserve_original=preserve_original,
        prioritize_subquestions=True,
    )

    assert result == expected


@pytest.mark.parametrize("flip", [False, True])
def test_top5_fills_a_slot_for_a_subquestion_whose_heads_overlap(flip: bool) -> None:
    original = _ranked(
        "shared-overview",
        "policy-overview",
        "general-rule",
        "example",
        "background",
        "historical-note",
        "interrupted-transition",
    )
    first = _ranked("policy-overview", "general-rule", "example", "first-example")
    second = _ranked(
        "shared-overview", "general-rule", "example", "interrupted-transition"
    )
    auxiliary = (second, first) if flip else (first, second)

    result = merge_subquery_results(
        original, auxiliary, top_k=5, prioritize_subquestions=True
    )

    assert [item.chunk.chunk_id for item in result.items] == [
        "shared-overview",
        "policy-overview",
        "general-rule",
        "example",
        "interrupted-transition",
    ]
    assert len(result.candidates) == len(
        {item.chunk.chunk_id for item in result.candidates}
    )
    assert result.retriever_version.endswith("+subqueries-v4")


def test_top5_does_not_promote_an_uncorroborated_overlapping_lane_hit() -> None:
    original = _ranked("shared", "policy", "overview", "example")
    first = _ranked("policy", "overview", "example", "another-example")
    second = _ranked("shared", "overview", "example", "tangential")

    result = merge_subquery_results(
        original, (first, second), top_k=5, prioritize_subquestions=True
    )

    assert [item.chunk.chunk_id for item in result.items] == [
        "shared",
        "policy",
        "overview",
        "example",
        "another-example",
    ]
    assert result.retriever_version.endswith("+subqueries-v4")


def test_automatic_top5_reserves_a_corroborated_distinct_hit() -> None:
    original = _ranked("shared", "example", "overview", "history", "general", "limit")
    first = _ranked("example", "history", "shared", "both", "limit")
    second = _ranked("shared", "general", "example", "overview", "both", "history")

    explicit = merge_subquery_results(
        original, (first, second), 5, prioritize_subquestions=True
    )
    automatic = merge_subquery_results(
        original,
        (first, second),
        5,
        prioritize_subquestions=True,
        reserve_distinct_evidence=True,
    )

    assert "limit" not in {hit.chunk.chunk_id for hit in explicit.items}
    assert [hit.chunk.chunk_id for hit in automatic.items][:2] == ["shared", "example"]
    assert automatic.items[4].chunk.chunk_id == "limit"
    assert len(automatic.items) == 5
    assert set(automatic.candidates) == set(explicit.candidates)


@pytest.mark.parametrize("qualifies", ["already_covered", "uncorroborated", "shared"])
def test_automatic_top5_keeps_coverage_without_a_distinct_missing_hit(
    qualifies: str,
) -> None:
    original = _ranked(
        "overview",
        "first-answer",
        "second-answer",
        "history",
        "unrelated",
        "first-other",
    )
    first = _ranked("first-answer", "first-example", "first-other")
    second = _ranked("second-answer", "second-example", "new")
    if qualifies == "shared":
        first = _ranked("overview", "second-answer", "history", "first-other")
        second = _ranked("second-answer", "overview", "first-other")
    elif qualifies == "uncorroborated":
        original = _ranked(
            "overview", "first-answer", "second-answer", "history", "unrelated"
        )

    explicit = merge_subquery_results(
        original, (first, second), 5, prioritize_subquestions=True
    )
    automatic = merge_subquery_results(
        original,
        (first, second),
        5,
        prioritize_subquestions=True,
        reserve_distinct_evidence=True,
    )

    assert automatic.items == explicit.items
