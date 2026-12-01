"""Pydantic models for the research API (docs/ARCHITECTURE.md §11)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.agents.base import Budget
from app.domain.enums import ComparisonStatus
from app.domain.run_state import RunPhase, RunStatus

QUERY_EXAMPLE = "What are the tradeoffs of solid-state batteries for electric vehicles?"


class BudgetIn(BaseModel):
    """Per-run limits. Hitting one triggers early synthesis, not a failure."""

    model_config = ConfigDict(extra="forbid")

    max_steps: int = Field(12, ge=1, le=50)
    max_searches: int = Field(15, ge=1, le=60)
    max_llm_calls: int = Field(40, ge=1, le=150)
    max_tokens: int = Field(200_000, ge=1_000, le=2_000_000)
    deadline_seconds: int = Field(600, ge=30, le=1_800)

    def to_domain(self) -> Budget:
        return Budget(**self.model_dump())


class QueryIn(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"query": QUERY_EXAMPLE}]})

    query: str = Field(
        min_length=5, max_length=2_000, description="One research question in natural language"
    )
    architecture: str | None = Field(
        None, description="react, plan_parallel or critique; defaults to the server's DEFAULT_ARCHITECTURE"
    )
    budget: BudgetIn = Field(default_factory=BudgetIn)

    @field_validator("query")
    @classmethod
    def _collapse_whitespace(cls, value: str) -> str:
        return " ".join(value.split())


class CompareIn(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"query": QUERY_EXAMPLE}]})

    query: str = Field(min_length=5, max_length=2_000)
    budget: BudgetIn = Field(default_factory=BudgetIn)

    @field_validator("query")
    @classmethod
    def _collapse_whitespace(cls, value: str) -> str:
        return " ".join(value.split())


class RunLinks(BaseModel):
    status: str
    result: str
    trace: str
    cancel: str

    @classmethod
    def for_run(cls, run_id: uuid.UUID) -> RunLinks:
        base = f"/research/{run_id}"
        return cls(
            status=f"{base}/status", result=f"{base}/result", trace=f"{base}/trace", cancel=f"{base}/cancel"
        )


class RunAccepted(BaseModel):
    run_id: uuid.UUID
    status: RunStatus
    architecture: str
    links: RunLinks


class Progress(BaseModel):
    steps_completed: int
    searches: int
    llm_calls: int


class RunStatusOut(BaseModel):
    run_id: uuid.UUID
    architecture: str
    status: RunStatus
    phase: RunPhase | None
    attempt: int
    progress: Progress
    error: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class SourceOut(BaseModel):
    id: uuid.UUID
    url: str
    title: str | None
    domain: str
    cited: bool
    citation_number: int | None


class RunResultOut(BaseModel):
    run_id: uuid.UUID
    architecture: str
    status: RunStatus
    query: str
    report: dict[str, Any]
    markdown: str
    citation_stats: dict[str, Any]
    sources: list[SourceOut]
    usage: dict[str, Any]
    started_at: datetime | None
    finished_at: datetime | None


class PlanOut(BaseModel):
    version: int
    reason: str
    content: dict[str, Any]
    created_at: datetime


class GuardrailEventOut(BaseModel):
    stage: str
    guardrail: str
    action: str
    reason: str
    created_at: datetime


class TraceOut(BaseModel):
    run_id: uuid.UUID
    architecture: str
    status: RunStatus
    trace_id: str | None
    jaeger_url: str | None
    plans: list[PlanOut]
    steps: list[dict[str, Any]]
    guardrail_events: list[GuardrailEventOut]


class ArchitectureOut(BaseModel):
    name: str
    description: str
    control_flow: str
    model_roles: list[str]
    allowed_tools: list[str]
    implementation: str = Field(
        description="'langgraph' when the real graph is in place, 'placeholder' until Phase 7"
    )
    default_budget: BudgetIn
    graph_mermaid: str


class CompareAccepted(BaseModel):
    comparison_id: uuid.UUID
    status: ComparisonStatus
    run_ids: dict[str, uuid.UUID]
    links: dict[str, str]


class ComparisonRunOut(BaseModel):
    run_id: uuid.UUID
    architecture: str
    status: RunStatus
    phase: RunPhase | None


class EvaluationOut(BaseModel):
    run_id: uuid.UUID
    overall_score: float
    rank: int
    metrics: dict[str, Any]
    architecture: str
    judge_scores: dict[str, Any]
    judge_model: str
    judge_prompt_version: str
    rationale: str


class ComparisonOut(BaseModel):
    comparison_id: uuid.UUID
    query: str
    status: ComparisonStatus
    runs: list[ComparisonRunOut]
    evaluations: list[EvaluationOut]
    winner_run_id: uuid.UUID | None
    summary: str | None
    created_at: datetime
    finished_at: datetime | None
