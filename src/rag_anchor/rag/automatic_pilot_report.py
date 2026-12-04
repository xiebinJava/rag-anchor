"""Versioned measurements required to approve automatic decomposition."""

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class Approval(BaseModel, extra="forbid"):
    knowledge_base_id: str = Field(min_length=1, max_length=128)
    policy_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    report_id: str = Field(pattern=r"^[\w-]{1,128}$")
    index_id: str = Field(min_length=1, max_length=128)
    status: Literal["passed"]


class Holdout(BaseModel, extra="forbid"):
    knowledge_base_id: str = Field(min_length=1, max_length=128)
    index_id: str = Field(min_length=1, max_length=128)
    dataset_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    paired: Literal[16]
    double_questions: Literal[6]
    single_questions: Literal[4]
    partial_questions: Literal[3]
    unanswerable_questions: Literal[3]
    baseline_complete: int = Field(ge=0, le=6)
    candidate_complete: int = Field(ge=0, le=6)
    baseline_direct_citations: int = Field(ge=0, le=6)
    candidate_direct_citations: int = Field(ge=0, le=6)
    baseline_complete_with_citations: int = Field(ge=0, le=6)
    candidate_complete_with_citations: int = Field(ge=0, le=6)
    candidate_partials_correct: Literal[3]
    candidate_refusals_correct: Literal[3]
    candidate_false_splits: Literal[0]
    candidate_invalid_citations: Literal[0]

    @model_validator(mode="after")
    def check_no_regressions(self) -> "Holdout":
        baseline = (
            self.baseline_complete,
            self.baseline_direct_citations,
            self.baseline_complete_with_citations,
        )
        candidate = (
            self.candidate_complete,
            self.candidate_direct_citations,
            self.candidate_complete_with_citations,
        )
        if any(
            before > after for before, after in zip(baseline, candidate, strict=True)
        ):
            raise ValueError("held-out quality regressed")
        if any(result[2] > min(result[:2]) for result in (baseline, candidate)):
            raise ValueError("inconsistent combined metric")
        return self


class GateReport(BaseModel, extra="forbid"):
    approval: Approval
    regression_cases: Literal[30]
    regression_fixed_replay_passed: Literal[True]
    regression_automatic_passed: Literal[True]
    regression_dataset_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    holdouts: tuple[Holdout, Holdout]
    warmups_each: Literal[5]
    baseline_p95_ms: float = Field(ge=0, allow_inf_nan=False)
    candidate_p95_ms: float = Field(ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def check_release_gate(self) -> "GateReport":
        if len({holdout.knowledge_base_id for holdout in self.holdouts}) != 2:
            raise ValueError("two distinct held-out libraries are required")
        if not any(
            row.knowledge_base_id == self.approval.knowledge_base_id
            and row.index_id == self.approval.index_id
            for row in self.holdouts
        ):
            raise ValueError("the pilot index must have passed the held-out evaluation")
        improvement = sum(
            row.candidate_complete_with_citations - row.baseline_complete_with_citations
            for row in self.holdouts
        )
        if improvement < 2 or self.candidate_p95_ms - self.baseline_p95_ms > 2500:
            raise ValueError("quality or latency did not meet the trial gate")
        return self
