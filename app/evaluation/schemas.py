"""What the judge model must return. Strict schemas: an answer with unknown fields
fails validation and triggers the gateway's repair retry."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from app.llm.schemas import StrictModel

DIMENSIONS = ("comprehensiveness", "depth", "grounding", "relevance", "clarity")


class DimensionScores(StrictModel):
    comprehensiveness: int = Field(ge=1, le=10)
    depth: int = Field(ge=1, le=10)
    grounding: int = Field(ge=1, le=10)
    relevance: int = Field(ge=1, le=10)
    clarity: int = Field(ge=1, le=10)

    def as_dict(self) -> dict[str, int]:
        return {d: getattr(self, d) for d in DIMENSIONS}


class PairVerdict(StrictModel):
    report_a: DimensionScores
    report_b: DimensionScores
    winner: Literal["A", "B", "tie"]
    reasoning: str = Field(description="The decisive differences, at most four sentences")


class ClaimLabel(StrictModel):
    claim_id: int = Field(ge=1)
    label: Literal["supported", "partial", "unsupported"]


class GroundingVerdict(StrictModel):
    labels: list[ClaimLabel]
