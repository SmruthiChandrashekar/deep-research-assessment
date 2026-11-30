"""Run lifecycle: statuses, phases, failure codes and the legal transitions.

Statuses match the brief exactly (queued, planning, running, done, failed) plus
``cancelled``. While a run is ``running``, ``RunPhase`` gives finer progress.
Only the run orchestrator changes a run's status, and it always goes through
``ensure_transition`` so an illegal move raises instead of corrupting data.

See docs/ARCHITECTURE.md §6.
"""

from __future__ import annotations

from enum import StrEnum


class RunStatus(StrEnum):
    QUEUED = "queued"
    PLANNING = "planning"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunPhase(StrEnum):
    """Progress detail shown while the status is ``running``."""

    RESEARCHING = "researching"
    REPLANNING = "replanning"
    CRITIQUING = "critiquing"
    SYNTHESIZING = "synthesizing"


class FailureCode(StrEnum):
    DEADLINE_EXCEEDED = "deadline_exceeded"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    GUARDRAIL_BLOCKED = "guardrail_blocked"
    ALL_WORKERS_FAILED = "all_workers_failed"
    WORKER_LOST = "worker_lost"
    INTERNAL_ERROR = "internal_error"


TERMINAL_STATUSES: frozenset[RunStatus] = frozenset(
    {RunStatus.DONE, RunStatus.FAILED, RunStatus.CANCELLED}
)

_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.QUEUED: frozenset({RunStatus.PLANNING, RunStatus.FAILED, RunStatus.CANCELLED}),
    # A worker that dies mid-run has its job requeued by the reaper, so the run
    # returns to QUEUED until the attempt limit is reached.
    RunStatus.PLANNING: frozenset(
        {RunStatus.RUNNING, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.QUEUED}
    ),
    RunStatus.RUNNING: frozenset(
        {RunStatus.DONE, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.QUEUED}
    ),
    RunStatus.DONE: frozenset(),
    RunStatus.FAILED: frozenset(),
    RunStatus.CANCELLED: frozenset(),
}


class InvalidTransition(ValueError):
    def __init__(self, current: RunStatus, target: RunStatus) -> None:
        super().__init__(f"illegal run status transition: {current.value} -> {target.value}")
        self.current = current
        self.target = target


def is_terminal(status: RunStatus) -> bool:
    return status in TERMINAL_STATUSES


def allowed_transitions(status: RunStatus) -> frozenset[RunStatus]:
    return _TRANSITIONS[status]


def can_transition(current: RunStatus, target: RunStatus) -> bool:
    return target in _TRANSITIONS[current]


def ensure_transition(current: RunStatus, target: RunStatus) -> RunStatus:
    """Return ``target`` if the move is legal, otherwise raise ``InvalidTransition``."""
    if not can_transition(current, target):
        raise InvalidTransition(current, target)
    return target
