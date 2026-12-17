import random

import pytest

from app.orchestrator.policy import JobError, PermanentJobError, RetryPolicy, is_retryable_exception
from app.orchestrator.scheduler import CycleError, resolve_state, topological_order


def test_topological_order_respects_dependencies():
    graph = {"fin": ["e1", "e2"], "e1": ["x1"], "e2": ["x2"], "x1": [], "x2": []}
    order = topological_order(graph)
    pos = {n: i for i, n in enumerate(order)}
    for node, deps in graph.items():
        for d in deps:
            assert pos[d] < pos[node]


def test_cycle_is_rejected():
    with pytest.raises(CycleError):
        topological_order({"a": ["b"], "b": ["c"], "c": ["a"]})


def test_unknown_dependency_is_rejected():
    with pytest.raises(CycleError):
        topological_order({"a": ["ghost"]})


@pytest.mark.parametrize("rule,deps,expected", [
    ("all_success", [], "queued"),
    ("all_success", ["succeeded"], "queued"),
    ("all_success", ["running"], None),
    ("all_success", ["dead"], "skipped"),
    ("all_success", ["succeeded", "skipped"], "skipped"),
    ("all_success", ["running", "dead"], "skipped"),  # fail fast
    ("all_done", ["succeeded", "dead"], "queued"),
    ("all_done", ["succeeded", "running"], None),
    ("all_done", ["skipped", "cancelled"], "queued"),
])
def test_trigger_rules(rule, deps, expected):
    assert resolve_state(rule, deps) == expected


def test_backoff_grows_exponentially_and_is_capped():
    p = RetryPolicy(max_attempts=10, base_delay=1.0, max_delay=8.0, jitter=False)
    assert [p.backoff(n) for n in range(1, 7)] == [1.0, 2.0, 4.0, 8.0, 8.0, 8.0]


def test_backoff_jitter_stays_within_bounds():
    p = RetryPolicy(max_attempts=5, base_delay=2.0, max_delay=30.0)
    rng = random.Random(42)
    for attempt in range(1, 6):
        exp = min(30.0, 2.0 * 2 ** (attempt - 1))
        for _ in range(50):
            d = p.backoff(attempt, rng)
            assert exp / 2 <= d <= exp


def test_should_retry():
    p = RetryPolicy(max_attempts=3)
    assert p.should_retry(1, True) and p.should_retry(2, True)
    assert not p.should_retry(3, True)
    assert not p.should_retry(1, False)


def test_error_classification():
    class RateLimitError(Exception): ...
    class AuthenticationError(Exception): ...
    assert is_retryable_exception(RateLimitError())
    assert is_retryable_exception(TimeoutError())
    assert not is_retryable_exception(AuthenticationError())
    assert is_retryable_exception(JobError("x"))
    assert not is_retryable_exception(PermanentJobError("x"))
