import pytest

from app.domain.run_state import (
    TERMINAL_STATUSES,
    InvalidTransition,
    RunStatus,
    can_transition,
    ensure_transition,
    is_terminal,
)


def test_status_values_match_the_brief():
    assert {s.value for s in RunStatus} >= {"queued", "planning", "running", "done", "failed"}


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (RunStatus.QUEUED, RunStatus.PLANNING),
        (RunStatus.PLANNING, RunStatus.RUNNING),
        (RunStatus.RUNNING, RunStatus.DONE),
        (RunStatus.RUNNING, RunStatus.FAILED),
        (RunStatus.RUNNING, RunStatus.QUEUED),  # worker lost, job requeued
        (RunStatus.QUEUED, RunStatus.CANCELLED),
    ],
)
def test_legal_transitions(current, target):
    assert can_transition(current, target)
    assert ensure_transition(current, target) is target


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (RunStatus.QUEUED, RunStatus.DONE),       # cannot skip the work
        (RunStatus.DONE, RunStatus.RUNNING),      # terminal states are final
        (RunStatus.FAILED, RunStatus.QUEUED),
        (RunStatus.PLANNING, RunStatus.DONE),
    ],
)
def test_illegal_transitions_raise(current, target):
    assert not can_transition(current, target)
    with pytest.raises(InvalidTransition):
        ensure_transition(current, target)


def test_terminal_statuses_have_no_exits():
    for status in TERMINAL_STATUSES:
        assert is_terminal(status)
        assert not any(can_transition(status, target) for target in RunStatus)
