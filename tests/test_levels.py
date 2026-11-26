"""
Pure level rules — no database, no market hours, no daemon.

These are the rules that decide WHAT HAPPENS. Under the old design they were
welded to file I/O and a live ZMQ socket, so they could only be exercised by
running the whole system against a live market — which is why the duplicate
alert flood reached production. Here they run in milliseconds.

Run:  venv/bin/pytest tests/test_levels.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from market.levels import (  # noqa: E402
    build_levels, breached, classify, closes_thesis, is_beyond,
    already_beyond_at_open,
    CALL, PUT, SAFE, RISKY,
    COMPLETION_PARTIAL, COMPLETION_FULL, ENTRY_SIGNAL, RANGE_ENTRY,
)


# --------------------------------------------------------------- safe / risky

def test_call_safe_is_the_higher_strike():
    """Call walls sit above spot, so the higher strike is further away = safe."""
    lv = build_levels([
        (CALL, "1st_highest", 1550.0, 1550.30),
        (CALL, "2nd_highest", 1560.0, 1560.40),
    ])
    assert {l.strike: l.label for l in lv} == {1550.0: RISKY, 1560.0: SAFE}


def test_put_safe_is_the_lower_strike():
    """Put walls sit below spot, so the lower strike is further away = safe."""
    lv = build_levels([
        (PUT, "1st_highest", 1500.0, 1499.70),
        (PUT, "2nd_highest", 1490.0, 1489.60),
    ])
    assert {l.strike: l.label for l in lv} == {1500.0: RISKY, 1490.0: SAFE}


def test_single_monitored_level_is_safe():
    """
    When the 2nd wall's qualification gate is shut it is not monitored at all,
    so the survivor is both nearest and furthest — it IS the safe wall and must
    be able to complete the thesis. Labelling it against an unmonitored strike
    would mark it risky and leave the thesis unable to ever finish.
    """
    assert build_levels([(CALL, "1st_highest", 1550.0, 1550.30)])[0].label == SAFE
    assert build_levels([(PUT, "1st_highest", 1500.0, 1499.70)])[0].label == SAFE


def test_sides_are_labelled_independently():
    lv = build_levels([
        (CALL, "1st_highest", 1550.0, 1550.30),
        (CALL, "2nd_highest", 1560.0, 1560.40),
        (PUT, "1st_highest", 1500.0, 1499.70),
    ])
    by_side = {(l.side, l.strike): l.label for l in lv}
    assert by_side[(CALL, 1560.0)] == SAFE
    assert by_side[(CALL, 1550.0)] == RISKY
    assert by_side[(PUT, 1500.0)] == SAFE


# ------------------------------------------------------------------ breached

def test_is_beyond_direction():
    assert is_beyond(1551, 1550.30, CALL)
    assert not is_beyond(1549, 1550.30, CALL)
    assert is_beyond(1499, 1499.70, PUT)
    assert not is_beyond(1501, 1499.70, PUT)


def test_price_exactly_on_the_level_counts_as_beyond():
    assert is_beyond(1550.30, 1550.30, CALL)
    assert is_beyond(1499.70, 1499.70, PUT)


def test_already_beyond_is_breached():
    """
    Level-based, not transition-based: price does not have to CROSS. A gap
    opening straight through a wall must register on the first tick of the day.
    """
    lv = build_levels([(CALL, "1st_highest", 1550.0, 1550.30)])
    assert len(breached(1580.0, lv)) == 1


def test_breached_fires_on_every_tick_while_price_stays_beyond():
    """
    Sitting beyond a level returns it EVERY tick. Suppressing the repeat is the
    dedup key's job, not this rule's — conflating the two is what produced the
    original flood.
    """
    lv = build_levels([(CALL, "1st_highest", 1550.0, 1550.30)])
    assert all(len(breached(1551.0, lv)) == 1 for _ in range(40))


def test_not_breached_below_the_level():
    lv = build_levels([(CALL, "1st_highest", 1550.0, 1550.30)])
    assert breached(1549.99, lv) == []


# ------------------------------------------------------------------ classify

def _call_pair():
    return build_levels([
        (CALL, "1st_highest", 1550.0, 1550.30),
        (CALL, "2nd_highest", 1560.0, 1560.40),
    ])


def _put_pair():
    return build_levels([
        (PUT, "1st_highest", 1500.0, 1499.70),
        (PUT, "2nd_highest", 1490.0, 1489.60),
    ])


def test_bullish_safe_call_is_full_completion():
    safe = [l for l in _call_pair() if l.label == SAFE][0]
    assert classify(safe, +5.0) == COMPLETION_FULL


def test_bullish_risky_call_is_partial_completion():
    """The near wall is a waypoint — the move may still run to the far wall."""
    risky = [l for l in _call_pair() if l.label == RISKY][0]
    assert classify(risky, +5.0) == COMPLETION_PARTIAL


def test_bearish_safe_put_is_full_completion():
    safe = [l for l in _put_pair() if l.label == SAFE][0]
    assert classify(safe, -5.0) == COMPLETION_FULL


def test_wrong_side_wall_is_an_entry_signal():
    """Price moved against the thesis — a contrarian entry, not a completion."""
    put_safe = [l for l in _put_pair() if l.label == SAFE][0]
    call_safe = [l for l in _call_pair() if l.label == SAFE][0]
    assert classify(put_safe, +5.0) == ENTRY_SIGNAL
    assert classify(call_safe, -5.0) == ENTRY_SIGNAL


def test_zero_or_missing_conviction_is_range_entry():
    lv = _call_pair()[0]
    assert classify(lv, 0) == RANGE_ENTRY
    assert classify(lv, None) == RANGE_ENTRY


# ------------------------------------------------- already_beyond_at_open

def test_unknown_spot_at_open_never_suppresses():
    """
    THE SAFETY PROPERTY. Every thesis opened before spot_at_open existed carries
    NULL, and all of them must keep behaving exactly as they did. Missing
    information can never be grounds for silencing an alert.
    """
    call = build_levels([(CALL, "1st_highest", 1550.0, 1550.30)])[0]
    put = build_levels([(PUT, "1st_highest", 1500.0, 1499.70)])[0]
    assert already_beyond_at_open(call, None) is False
    assert already_beyond_at_open(put, None) is False


def test_call_wall_behind_price_at_open_is_flagged():
    """Spot was already above the call wall when the story began — no move to it."""
    call = build_levels([(CALL, "1st_highest", 1550.0, 1550.30)])[0]
    assert already_beyond_at_open(call, 1600.0) is True     # opened above the wall
    assert already_beyond_at_open(call, 1500.0) is False    # opened below — a real move


def test_put_wall_behind_price_at_open_is_flagged():
    put = build_levels([(PUT, "1st_highest", 1500.0, 1499.70)])[0]
    assert already_beyond_at_open(put, 1450.0) is True      # opened below the wall
    assert already_beyond_at_open(put, 1550.0) is False     # opened above — a real move


def test_spot_exactly_on_the_wall_at_open_counts_as_beyond():
    """Consistent with is_beyond, where price ON the level is already breached."""
    call = build_levels([(CALL, "1st_highest", 1550.0, 1550.30)])[0]
    assert already_beyond_at_open(call, 1550.0) is True


def test_gap_case_is_preserved():
    """
    The stated requirement: a wall that WAS ahead at open and was later gapped
    past must still alert. Only walls that were never ahead are suppressed —
    that distinction is the whole reason spot_at_open is stored.
    """
    call = build_levels([(CALL, "1st_highest", 1550.0, 1550.30)])[0]
    assert already_beyond_at_open(call, 1400.0) is False    # ahead at open -> still fires


# -------------------------------------------------------------- closes_thesis

def test_only_full_completion_closes_the_thesis():
    """
    A thesis must not be retired at the near wall — it may have been pointing
    at a much larger move ending at the far wall.
    """
    assert closes_thesis(COMPLETION_FULL)
    assert not closes_thesis(COMPLETION_PARTIAL)
    assert not closes_thesis(ENTRY_SIGNAL)
    assert not closes_thesis(RANGE_ENTRY)
