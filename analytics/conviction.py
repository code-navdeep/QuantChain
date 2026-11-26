"""
Conviction — how strongly the system believes a directional story, and which way.

THIS IS THE MOST FUNDAMENTAL CALCULATION IN THE APPLICATION. Everything the
system asserts about direction descends from it: the Scores table's Net streak
column and row tints, the detail panel, the Charts-tab pies, the Sentiment
chart, the Telegram alert body, and — through `levels.classify` — which of the
five alert types a price event is reported as.

THE MODEL
    A "thesis" is a directional story the scorer builds by watching an OI wall
    move repeatedly in one direction. Each same-direction move increments its
    streak. Conviction IS the streak, signed by direction:

        conviction = ±streak                      HIGHER -> +, LOWER -> -

    A reversal opens a replacement thesis at streak 1, so conviction flips to
    ±1 in the new direction immediately rather than decaying through zero.

    The two sides are then averaged into the instrument's joint view — the NET
    streak:

        combined = (call_conviction + put_conviction) / 2

    so two agreeing streaks of 3 read +3, a lone streak of 3 reads +1.5, and a
    streak of 3 against a streak of 3 the other way reads 0. A side with no live
    thesis contributes 0.0 — NOT "no value". That is what makes a one-sided
    story read as half its side's streak, which is intended: one story is
    weaker evidence than two agreeing.

NO CURVE ANY MORE (2026-11-14)
    Until then conviction was ±(1 − 0.5^streak) × 10 — a "confidence" curve
    rising from 5.0 at streak 1 towards an asymptote of 10. The curve was an
    assumed shape: nothing had measured whether a second shift is worth half as
    much as the first. The streak is the observation itself, so it is what is
    stored and shown, and whether streak length predicts anything is a question
    for measurement. Database column names are unchanged; the scale is not —
    `combined_conviction` now lives in whole and half streaks, not in (−10, +10).

INVARIANT
    Conviction may only ever be derived from an OPEN thesis. A closed thesis
    still carries its final streak, so deriving conviction from one would report
    a confident direction forever on a move that already finished. Nothing would
    crash — every screen would simply be wrong. See thesis_store.get_open_thesis.

WHY THIS LIVES HERE
    It previously existed as two inline copies in oi.py, and the alerter needed
    a third. Two copies of a formula agree only until someone edits one.
"""

# Direction values as stored in theses.direction.
HIGHER = 'HIGHER'
LOWER = 'LOWER'


def direction_sign(direction: str) -> int:
    """
    +1 for HIGHER, -1 for anything else.

    The `else` is deliberately permissive rather than strict: `direction` is
    written only by the scorer and constrained to HIGHER/LOWER at the point of
    the shift comparison, so an unexpected value indicates corruption upstream,
    not a call this function should be interpreting.
    """
    return +1 if direction == HIGHER else -1


def conviction(direction: str, streak: int) -> float:
    """
    Signed conviction for one side's thesis: the streak, with the direction's
    sign. A float, because `combine` halves it and the stored column is REAL.

    streak 0 yields exactly 0.0, which is what a side with no thesis reports.
    """
    return float(direction_sign(direction) * streak)


def combine(call_conviction: float, put_conviction: float) -> float:
    """
    The instrument's joint view from its two sides — the NET streak.

    Callers must pass 0.0 — not None — for a side with no live thesis.
    """
    return (call_conviction + put_conviction) / 2.0
