"""Enumerations stored in the database (besides run status and phase, which live in
``run_state.py`` with their transition rules).

They are persisted as strings with CHECK constraints rather than native PostgreSQL
enum types, so adding a value later is a one-line migration
(docs/adr/010-string-enums-with-check-constraints.md).
"""

from __future__ import annotations

from enum import StrEnum


class StepType(StrEnum):
    NODE = "node"  # a LangGraph node with no more specific type
    PLAN = "plan"
    WORKER = "worker"
    SEARCH = "search"
    FETCH = "fetch"
    LLM_CALL = "llm_call"
    TOOL_CALL = "tool_call"
    CRITIQUE = "critique"
    REVISE = "revise"
    SYNTHESIZE = "synthesize"
    GUARDRAIL = "guardrail"


class StepStatus(StrEnum):
    RUNNING = "running"  # inserted when the step starts, so children can reference it
    OK = "ok"
    ERROR = "error"


class JobType(StrEnum):
    RUN_RESEARCH = "run_research"
    EVALUATE_COMPARISON = "evaluate_comparison"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class ComparisonStatus(StrEnum):
    PENDING = "pending"  # runs queued or running
    EVALUATING = "evaluating"  # all runs terminal, evaluation job queued
    DONE = "done"
    FAILED = "failed"
