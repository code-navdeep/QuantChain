"""
The conviction formula — the most fundamental calculation in the application.

Everything the system asserts about direction descends from it: the Scores
table's Net streak column and row tints, the detail panel, the pies, the
Sentiment chart, the Telegram body, and — through levels.classify — which of the
five alert types a price event is reported as.

It lived as two inline copies in oi.py until 2026-08-01 and now has exactly one
definition, in analytics/conviction.py. Since 2026-11-14 that definition is the
SIGNED STREAK — the 0-10 confidence curve `(1 - 0.5^streak) x 10` is gone, so
conviction(HIGHER, 3) is 3.0, not 8.75, and a lone streak of 3 combines to 1.5.

The last test replays the formula against EVERY row of the live
component_scores.db and asserts it reproduces what production actually computed.
That is a differential against real output, not a hand-written expectation. It
skips when the database is absent or empty — which it is, by design, until the
first session after the schema change.

Read-only. No production database is written.

Run:  venv/bin/pytest tests/test_conviction.py
"""

import os
import sqlite3
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from analytics import conviction as C  # noqa: E402
from analytics.conviction import (  # noqa: E402
    conviction, combine, direction_sign, HIGHER, LOWER,
)

SCORES_DB = os.path.join(PROJECT_ROOT, "data", "component_scores.db")


# ------------------------------------------------------------- the streak

def test_conviction_is_the_streak_with_a_sign():
    """No curve: a streak of n reads exactly ±n."""
    assert conviction(HIGHER, 1) == 1.0
    assert conviction(HIGHER, 3) == 3.0
    assert conviction(LOWER, 1) == -1.0
    assert conviction(LOWER, 4) == -4.0


def test_no_streak_is_zero():
    """streak 0 is what a side with no live thesis reports."""
    assert conviction(HIGHER, 0) == 0.0
    assert conviction(LOWER, 0) == 0.0


def test_the_confidence_curve_is_gone():
    """
    ⚠ The point of the change. `confidence_score` — (1 - 0.5^streak) x 10 — was
    an assumed shape with nothing measured behind it. Reintroducing it under any
    name puts an unmeasured curve back between the observation and every screen.
    """
    assert not hasattr(C, 'confidence_score')
    assert conviction(HIGHER, 3) != pytest.approx(8.75)


def test_it_grows_without_bound():
    """A longer streak is always a larger conviction; there is no asymptote."""
    assert all(conviction(HIGHER, n) < conviction(HIGHER, n + 1) for n in range(0, 30))
    assert conviction(HIGHER, 50) == 50.0


# -------------------------------------------------------------------- the sign

def test_direction_supplies_the_sign():
    assert direction_sign(HIGHER) == +1
    assert direction_sign(LOWER) == -1


def test_a_reversal_is_full_magnitude_immediately():
    """
    A reversal opens a replacement thesis at streak 1, so conviction flips to ±1
    in the new direction rather than decaying through zero.
    """
    assert conviction(HIGHER, 1) == +1.0
    assert conviction(LOWER, 1) == -1.0


# ----------------------------------------------------------------- the combine

def test_two_agreeing_sides():
    assert combine(conviction(HIGHER, 3), conviction(HIGHER, 3)) == 3.0


def test_one_sided_story_reads_as_half():
    """
    An absent side contributes 0.0, so a lone story reads as half its own
    streak. Intended: one story is weaker evidence than two agreeing. This is
    the only way a .5 enters the net streak.
    """
    assert combine(conviction(HIGHER, 3), 0.0) == 1.5
    assert combine(0.0, conviction(LOWER, 1)) == -0.5


def test_opposing_sides_cancel():
    assert combine(conviction(HIGHER, 3), conviction(LOWER, 3)) == 0.0


def test_unequal_opposing_sides_net_out():
    """Call streak 3 against put streak 1 is a net +1."""
    assert combine(conviction(HIGHER, 3), conviction(LOWER, 1)) == 1.0


# ------------------------------------------- differential against real output

@pytest.mark.skipif(not os.path.exists(SCORES_DB), reason="no live component_scores.db")
def test_reproduces_every_historical_row():
    """
    THE EXTRACTION PROOF. For every scored row ever written, the extracted
    functions must reproduce the stored values exactly:

        |conviction(direction, streak)| == streak == |stored conviction|
        combine(call, put) == the stored combined_conviction

    If a future edit changes the sign convention or the combine — or quietly
    puts a curve back — this fails against real production output rather than
    against an assumption.
    """
    conn = sqlite3.connect(f"file:{SCORES_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT call_streak, call_conviction, "
        "       put_streak,  put_conviction, "
        "       combined_conviction FROM component_scores "
        "WHERE call_streak IS NOT NULL AND put_streak IS NOT NULL"
    ).fetchall()
    conn.close()

    if not rows:
        pytest.skip("component_scores.db has no scored rows yet")

    checked = 0
    for r in rows:
        for streak, stored_conv in (
            (r["call_streak"], r["call_conviction"]),
            (r["put_streak"],  r["put_conviction"]),
        ):
            if stored_conv is None:
                continue
            assert abs(stored_conv) == pytest.approx(streak, abs=1e-12)
            # Recover the direction from the stored sign, then re-derive.
            direction = HIGHER if stored_conv >= 0 else LOWER
            assert conviction(direction, streak) == pytest.approx(stored_conv, abs=1e-12)
            checked += 1

        if None not in (r["call_conviction"], r["put_conviction"], r["combined_conviction"]):
            assert combine(r["call_conviction"], r["put_conviction"]) == \
                   pytest.approx(r["combined_conviction"], abs=1e-12)
            checked += 1

    assert checked > 0, "differential ran but asserted nothing"
