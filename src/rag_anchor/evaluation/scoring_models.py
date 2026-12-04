"""Inputs and observable output of the scoring stage."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from rag_anchor.providers.identity import ModelEvidenceCoverage

ScoreKey = Literal["faithfulness", "answer_correctness"]
SCORE_KEYS: tuple[ScoreKey, ...] = ("faithfulness", "answer_correctness")
ScoreReason = Literal[
    "not_applicable",
    "answer_unavailable",
    "source_unavailable",
    "no_statements",
    "invalid_score",
    "scoring_timeout",
    "scoring_error",
]
RETRYABLE_SCORE_REASONS = frozenset(
    {
        "source_unavailable",
        "no_statements",
        "invalid_score",
        "scoring_timeout",
        "scoring_error",
    }
)


class ScoringSourceUnavailable(Exception):
    """A saved scoring input became unreadable before dispatch."""


@dataclass(frozen=True, slots=True)
class ScoreSample:
    question: str
    answer: str
    reference: str
    contexts: tuple[str, ...]


class MetricScore(BaseModel):
    value: float | None = Field(default=None, ge=0, le=1)
    reason: ScoreReason | None = None
    judge_evidence: ModelEvidenceCoverage | None = None
    embedding_evidence: ModelEvidenceCoverage | None = None


class CaseScores(BaseModel):
    faithfulness: MetricScore
    answer_correctness: MetricScore

    def metric(self, name: ScoreKey) -> MetricScore:
        return self.faithfulness if name == "faithfulness" else self.answer_correctness

    def keep_scored(self, previous: CaseScores | None) -> CaseScores:
        if previous is None:
            return self
        return CaseScores(
            faithfulness=(
                self.faithfulness
                if previous.faithfulness.value is None
                else previous.faithfulness
            ),
            answer_correctness=(
                self.answer_correctness
                if previous.answer_correctness.value is None
                else previous.answer_correctness
            ),
        )

    @classmethod
    def unavailable(cls, reason: ScoreReason) -> CaseScores:
        return cls(
            faithfulness=MetricScore(reason=reason),
            answer_correctness=MetricScore(reason=reason),
        )


ScoringAction = Literal["start", "retry", "rescore"]


class ScoringConfiguration(BaseModel):
    ragas_version: str
    scoring_version: str
    judge_model: str
    judge_version: str
    embedding_model: str
    embedding_version: str
    embedding_dimensions: int


class ScoreMean(BaseModel):
    mean: float | None
    scored: int
    applicable: int


class ScoringSummary(BaseModel):
    job_id: str
    status: str
    reason: str | None
    config_key: str
    configuration: ScoringConfiguration
    rules_outdated: bool = False
    metrics: dict[ScoreKey, ScoreMean]


class ScoringSubmission(BaseModel):
    previous_job_id: str | None = Field(default=None, min_length=1, max_length=128)


class ScoringReceipt(BaseModel):
    job_id: str
