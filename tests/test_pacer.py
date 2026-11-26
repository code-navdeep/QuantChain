"""
services/pacer.py — the one pacing rule for the engine's Dhan requests.

Why twenty lines get a test file: the rule they replaced was wrong for the engine's
whole logged life and nothing noticed. `_adaptive_rate_limit` kept a cumulative error
count that never reset, so one refusal held the delay at ~3.3 s for the rest of the
day; its per-key bypass fired the bursts Dhan refuses; and the suite had no test
touching either. The engine ran at 17.7 minutes per sweep because of it.

These pin the three properties the 2026-11-16 measurements require:

  * a floor between ANY two requests, measured from the previous request's
    COMPLETION (sends land ~3.2 s apart at a 3 s floor — what Dhan accepted);
  * a refusal doubles the gap, up to a ceiling;
  * clean calls ease the gap back to the floor and never below it, so a refusal's
    influence is gone in about a minute — nothing outlives that.

The clock and the sleeper are injected, so nothing here waits.

Run:  venv/bin/python -m pytest tests/test_pacer.py -q
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.pacer import RequestPacer  # noqa: E402


class _Clock:
    def __init__(self, start=1000.0):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def _pacer(floor=3.0, ceiling=10.0):
    clock = _Clock()
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        clock.advance(seconds)

    return RequestPacer(floor, ceiling, clock=clock, sleep=sleep), clock, slept


# ============================================================================
# The floor
# ============================================================================
def test_the_first_request_does_not_wait():
    p, _, slept = _pacer()
    assert p.wait() == 0.0
    assert slept == []


def test_the_second_request_waits_out_the_floor():
    p, clock, slept = _pacer()
    p.wait()
    p.completed()
    clock.advance(0.2)                       # the next request comes 0.2 s later
    assert p.wait() == pytest.approx(2.8)
    assert slept == [pytest.approx(2.8)]


def test_the_gap_is_measured_from_the_previous_COMPLETION_not_its_send():
    """
    Dhan accepted the same combination at 3.2 s and refused it at 1.0 s; 3.0 s exactly
    is untested. Measuring from completion adds one round trip of margin to every gap
    for free, which is also what ohlc_engine does.
    """
    p, clock, _ = _pacer()
    p.wait()
    clock.advance(0.5)                       # the request took 0.5 s to come back
    p.completed()
    clock.advance(2.6)                       # 3.1 s after the send, 2.6 s after completion
    assert p.wait() == pytest.approx(0.4)    # the floor runs from completion


def test_a_long_enough_pause_means_no_wait():
    p, clock, slept = _pacer()
    p.wait()
    p.completed()
    clock.advance(5.0)
    assert p.wait() == 0.0
    assert slept == []


def test_the_gap_starts_at_the_floor_and_the_floor_must_be_positive():
    p, _, _ = _pacer(floor=3.0)
    assert p.gap == 3.0
    with pytest.raises(ValueError):
        RequestPacer(0)


# ============================================================================
# Back-off, and forgetting it
# ============================================================================
def test_a_refusal_doubles_the_gap():
    p, _, _ = _pacer()
    p.refused()
    assert p.gap == 6.0


def test_refusals_stop_at_the_ceiling():
    p, _, _ = _pacer(ceiling=10.0)
    for _ in range(6):
        p.refused()
    assert p.gap == 10.0


def test_clean_calls_ease_back_to_the_floor_and_never_below():
    """
    The old limiter's error count outlived the day. Here a refusal is forgotten in
    ~22 clean calls, and the gap can never undercut Dhan's limit.
    """
    p, _, _ = _pacer()
    p.refused()
    assert p.gap == 6.0
    for _ in range(40):
        p.succeeded()
    assert p.gap == 3.0
    p.succeeded()
    assert p.gap == 3.0


def test_a_backed_off_gap_is_what_the_next_wait_enforces():
    """
    The engine does NOT sleep separately after a 429 — it calls refused() and loops,
    and the next wait() is the whole back-off. So the wait must honour the new gap.
    """
    p, clock, _ = _pacer()
    p.wait()
    p.completed()
    p.refused()
    clock.advance(1.0)
    assert p.wait() == pytest.approx(5.0)
