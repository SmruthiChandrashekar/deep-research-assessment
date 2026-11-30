from app.llm.circuit_breaker import BreakerRegistry, BreakerState, CircuitBreaker


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def make(clock: FakeClock, changes: list | None = None) -> CircuitBreaker:
    return CircuitBreaker(
        "groq",
        failure_threshold=3,
        reset_timeout=30,
        clock=clock,
        on_state_change=(lambda name, old, new: changes.append((old, new))) if changes is not None else None,
    )


def test_opens_after_consecutive_failures():
    breaker = make(FakeClock())
    for _ in range(2):
        breaker.record_failure()
    assert breaker.state is BreakerState.CLOSED
    breaker.record_failure()
    assert breaker.state is BreakerState.OPEN
    assert breaker.allow_request() is False


def test_success_resets_the_failure_count():
    breaker = make(FakeClock())
    breaker.record_failure()
    breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()
    assert breaker.state is BreakerState.CLOSED


def test_half_open_allows_a_single_probe():
    clock = FakeClock()
    breaker = make(clock)
    for _ in range(3):
        breaker.record_failure()
    clock.now = 30
    assert breaker.state is BreakerState.HALF_OPEN
    assert breaker.allow_request() is True
    assert breaker.allow_request() is False  # second caller waits for the probe


def test_successful_probe_closes_failed_probe_reopens():
    clock = FakeClock()
    changes: list = []
    breaker = make(clock, changes)
    for _ in range(3):
        breaker.record_failure()
    clock.now = 30
    breaker.allow_request()
    breaker.record_failure()
    assert breaker.state is BreakerState.OPEN

    clock.now = 60
    breaker.allow_request()
    breaker.record_success()
    assert breaker.state is BreakerState.CLOSED
    assert changes == [
        (BreakerState.CLOSED, BreakerState.OPEN),
        (BreakerState.OPEN, BreakerState.HALF_OPEN),
        (BreakerState.HALF_OPEN, BreakerState.OPEN),
        (BreakerState.OPEN, BreakerState.HALF_OPEN),
        (BreakerState.HALF_OPEN, BreakerState.CLOSED),
    ]


def test_registry_reports_open_providers():
    clock = FakeClock()
    registry = BreakerRegistry(failure_threshold=1, reset_timeout=30, clock=clock)
    registry.get("groq").record_failure()
    registry.get("openrouter").record_success()
    assert registry.open_providers() == frozenset({"groq"})
