"""SQLAlchemy 2.0 models: the persistent record of every research run.

Design notes (docs/ARCHITECTURE.md §10, IMPLEMENTATION_PLAN.md Phase 4):

- Enums are strings with named CHECK constraints, not native PostgreSQL enums
  (docs/adr/010-string-enums-with-check-constraints.md).
- A naming convention gives every constraint and index a stable name, so
  migrations are deterministic and reviewable.
- Children of a run cascade on delete; a run's steps form a tree through
  ``parent_step_id``; plans are versioned per run.
- ``comparisons.winner_run_id`` and ``research_runs.comparison_id`` reference each
  other, so the winner FK is created after both tables (``use_alter``).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any, ClassVar

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.domain.enums import ComparisonStatus, JobStatus, JobType, StepStatus, StepType
from app.domain.run_state import RunPhase, RunStatus
from app.guardrails.base import Action, Stage

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

JSON = dict[str, Any]


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    # Fetch server-generated values (created_at, updated_at, …) with RETURNING on
    # INSERT and UPDATE. Otherwise they are expired after a write and reading them
    # later triggers a lazy load, which async SQLAlchemy forbids (MissingGreenlet).
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - read once by SQLAlchemy
    type_annotation_map: ClassVar[dict[Any, Any]] = {datetime: DateTime(timezone=True), JSON: JSONB}


def str_enum(enum: type[StrEnum], name: str) -> Enum:
    """Store a StrEnum by value as VARCHAR with a named CHECK constraint."""
    return Enum(
        enum,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=max(len(m.value) for m in enum),
        values_callable=lambda members: [m.value for m in members],
        validate_strings=True,
    )


def utcnow_column() -> Mapped[datetime]:
    return mapped_column(server_default=func.now())


# --------------------------------------------------------------------------- queries and runs


class ResearchQuery(Base):
    __tablename__ = "research_queries"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = utcnow_column()

    runs: Mapped[list[ResearchRun]] = relationship(back_populates="query", passive_deletes=True)


class ResearchRun(Base):
    __tablename__ = "research_runs"
    __table_args__ = (
        Index(None, "status", "created_at"),
        CheckConstraint("attempt >= 0", name="attempt_non_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    query_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("research_queries.id", ondelete="CASCADE"), index=True
    )
    comparison_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("comparisons.id", ondelete="SET NULL"), index=True
    )
    architecture: Mapped[str] = mapped_column(String(32))
    status: Mapped[RunStatus] = mapped_column(
        str_enum(RunStatus, "run_status"), default=RunStatus.QUEUED, server_default=RunStatus.QUEUED.value
    )
    phase: Mapped[RunPhase | None] = mapped_column(str_enum(RunPhase, "run_phase"))
    budget: Mapped[JSON] = mapped_column(default=dict, server_default=text("'{}'::jsonb"))
    usage: Mapped[JSON] = mapped_column(default=dict, server_default=text("'{}'::jsonb"))
    error: Mapped[JSON | None]
    trace_id: Mapped[str | None] = mapped_column(String(32))
    idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True)
    attempt: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    created_at: Mapped[datetime] = utcnow_column()
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]

    query: Mapped[ResearchQuery] = relationship(back_populates="runs")
    plans: Mapped[list[ResearchPlan]] = relationship(
        back_populates="run", order_by="ResearchPlan.version", passive_deletes=True
    )
    steps: Mapped[list[ResearchStep]] = relationship(
        back_populates="run", order_by="ResearchStep.seq", passive_deletes=True
    )
    sources: Mapped[list[Source]] = relationship(back_populates="run", passive_deletes=True)
    report: Mapped[Report | None] = relationship(back_populates="run", passive_deletes=True)


class ResearchPlan(Base):
    __tablename__ = "research_plans"
    __table_args__ = (
        UniqueConstraint("run_id", "version"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("research_runs.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    content: Mapped[JSON]
    reason: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = utcnow_column()

    run: Mapped[ResearchRun] = relationship(back_populates="plans")


class ResearchStep(Base):
    __tablename__ = "research_steps"
    __table_args__ = (UniqueConstraint("run_id", "seq"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("research_runs.id", ondelete="CASCADE"))
    parent_step_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("research_steps.id", ondelete="CASCADE"), index=True
    )
    attempt: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    seq: Mapped[int] = mapped_column(Integer)
    step_type: Mapped[StepType] = mapped_column(str_enum(StepType, "step_type"))
    name: Mapped[str] = mapped_column(String(128))
    node: Mapped[str | None] = mapped_column(String(64))  # LangGraph node name
    status: Mapped[StepStatus] = mapped_column(str_enum(StepStatus, "step_status"))
    input: Mapped[JSON] = mapped_column(default=dict, server_default=text("'{}'::jsonb"))
    output: Mapped[JSON | None]
    error: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(String(128))
    latency_ms: Mapped[int | None]
    tokens_in: Mapped[int | None]
    tokens_out: Mapped[int | None]
    span_id: Mapped[str | None] = mapped_column(String(16))
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]

    run: Mapped[ResearchRun] = relationship(back_populates="steps")


class Source(Base):
    __tablename__ = "sources"
    __table_args__ = (UniqueConstraint("run_id", "normalized_url"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("research_runs.id", ondelete="CASCADE"))
    url: Mapped[str] = mapped_column(Text)
    normalized_url: Mapped[str] = mapped_column(Text)
    domain: Mapped[str] = mapped_column(String(255))
    title: Mapped[str | None] = mapped_column(Text)
    snippet: Mapped[str | None] = mapped_column(Text)
    content_excerpt: Mapped[str | None] = mapped_column(Text)
    content_hash: Mapped[str | None] = mapped_column(String(64))
    retrieved_at: Mapped[datetime] = utcnow_column()
    cited: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    citation_number: Mapped[int | None]

    run: Mapped[ResearchRun] = relationship(back_populates="sources")


class Report(Base):
    __tablename__ = "reports"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("research_runs.id", ondelete="CASCADE"), unique=True)
    title: Mapped[str] = mapped_column(Text)
    structured: Mapped[JSON]
    markdown: Mapped[str] = mapped_column(Text)
    citation_stats: Mapped[JSON] = mapped_column(default=dict, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = utcnow_column()

    run: Mapped[ResearchRun] = relationship(back_populates="report")


class GuardrailEvent(Base):
    __tablename__ = "guardrail_events"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("research_runs.id", ondelete="CASCADE"), index=True
    )
    request_id: Mapped[str | None] = mapped_column(String(64))
    stage: Mapped[Stage] = mapped_column(str_enum(Stage, "guardrail_stage"))
    guardrail: Mapped[str] = mapped_column(String(64))
    action: Mapped[Action] = mapped_column(str_enum(Action, "guardrail_action"))
    reason: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[datetime] = utcnow_column()


# --------------------------------------------------------------------------- comparisons


class Comparison(Base):
    __tablename__ = "comparisons"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    query_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("research_queries.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[ComparisonStatus] = mapped_column(
        str_enum(ComparisonStatus, "comparison_status"),
        default=ComparisonStatus.PENDING,
        server_default=ComparisonStatus.PENDING.value,
    )
    winner_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("research_runs.id", ondelete="SET NULL", use_alter=True)
    )
    summary: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = utcnow_column()
    finished_at: Mapped[datetime | None]

    runs: Mapped[list[ResearchRun]] = relationship(foreign_keys=[ResearchRun.comparison_id])
    evaluations: Mapped[list[Evaluation]] = relationship(back_populates="comparison", passive_deletes=True)


class Evaluation(Base):
    __tablename__ = "evaluations"
    __table_args__ = (UniqueConstraint("comparison_id", "run_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    comparison_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("comparisons.id", ondelete="CASCADE"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("research_runs.id", ondelete="CASCADE"), index=True)
    metrics: Mapped[JSON]
    judge_scores: Mapped[JSON]
    judge_model: Mapped[str] = mapped_column(String(128))
    judge_prompt_version: Mapped[str] = mapped_column(String(32))
    rationale: Mapped[str] = mapped_column(Text)
    overall_score: Mapped[float] = mapped_column(Float)
    rank: Mapped[int]
    created_at: Mapped[datetime] = utcnow_column()

    comparison: Mapped[Comparison] = relationship(back_populates="evaluations")


# --------------------------------------------------------------------------- queue


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        # The worker's claim query scans only queued jobs, oldest first.
        Index(
            "ix_jobs_claimable",
            "run_after",
            "created_at",
            postgresql_where=text("status = 'queued'"),
        ),
        # The reaper scans only running jobs by heartbeat age.
        Index("ix_jobs_running_heartbeat", "heartbeat_at", postgresql_where=text("status = 'running'")),
        CheckConstraint("attempts >= 0 AND max_attempts >= 1", name="attempts_valid"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    type: Mapped[JobType] = mapped_column(str_enum(JobType, "job_type"))
    payload: Mapped[JSON]
    status: Mapped[JobStatus] = mapped_column(
        str_enum(JobStatus, "job_status"), default=JobStatus.QUEUED, server_default=JobStatus.QUEUED.value
    )
    attempts: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(default=3, server_default=text("3"))
    run_after: Mapped[datetime] = mapped_column(server_default=func.now())
    locked_by: Mapped[str | None] = mapped_column(String(128))
    locked_at: Mapped[datetime | None]
    heartbeat_at: Mapped[datetime | None]
    traceparent: Mapped[str | None] = mapped_column(String(128))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = utcnow_column()
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
