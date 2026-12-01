import pytest

from app.agents.base import Budget, BudgetExceeded, BudgetTracker


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_budget_rejects_non_positive_limits():
    with pytest.raises(ValueError, match="max_llm_calls"):
        Budget(max_llm_calls=0)


def test_check_raises_on_first_exhausted_limit():
    tracker = BudgetTracker(Budget(max_llm_calls=2), clock=FakeClock())
    tracker.record_llm_call(10, 5)
    tracker.check()  # one of two used: fine
    tracker.record_llm_call(10, 5)
    with pytest.raises(BudgetExceeded) as err:
        tracker.check()
    assert err.value.limit == "llm_calls"


def test_deadline_counts_against_the_budget():
    clock = FakeClock()
    tracker = BudgetTracker(Budget(deadline_seconds=100), clock=clock)
    clock.now = 100
    with pytest.raises(BudgetExceeded) as err:
        tracker.check()
    assert err.value.limit == "deadline"


def test_remaining_fraction_follows_the_tightest_limit():
    clock = FakeClock()
    tracker = BudgetTracker(Budget(max_searches=10, deadline_seconds=100), clock=clock)
    for _ in range(9):
        tracker.record_search()
    clock.now = 10
    assert tracker.remaining_fraction() == pytest.approx(0.1)


def test_usage_accumulates_tokens_and_cost():
    tracker = BudgetTracker(Budget(), clock=FakeClock())
    tracker.record_llm_call(100, 40, cost_usd=0.002)
    tracker.record_llm_call(50, 10, cost_usd=0.001)
    assert tracker.usage.tokens == 200
    assert tracker.usage.llm_calls == 2
    assert tracker.usage.est_cost_usd == pytest.approx(0.003)


def test_checks_can_target_specific_limits():
    tracker = BudgetTracker(Budget(max_searches=1), clock=FakeClock())
    tracker.record_search()
    tracker.check("llm_calls", "tokens", "deadline")  # searches used up: model calls still allowed
    with pytest.raises(BudgetExceeded) as err:
        tracker.check("searches")
    assert err.value.limit == "searches"


def test_reserved_searches_count_before_they_run_and_can_be_refunded():
    tracker = BudgetTracker(Budget(max_searches=2), clock=FakeClock())
    tracker.reserve_search()
    tracker.reserve_search()
    with pytest.raises(BudgetExceeded):
        tracker.reserve_search()  # a third parallel worker is refused up front
    tracker.refund_search()
    tracker.reserve_search()
    assert tracker.usage.searches == 2


def test_grace_allows_the_final_synthesis_but_never_past_the_deadline():
    clock = FakeClock()
    tracker = BudgetTracker(Budget(max_llm_calls=1, deadline_seconds=10), clock=clock)
    tracker.record_llm_call(1, 1)
    with tracker.grace():
        tracker.check()
        clock.now = 10
        with pytest.raises(BudgetExceeded) as err:
            tracker.check()
    assert err.value.limit == "deadline"
