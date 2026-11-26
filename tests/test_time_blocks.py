"""
The 15-minute time-block convention, and the hard session gate.

THE CONVENTION: blocks 1–25.
    block  1   09:15:00 – 09:29:59
    block 25   15:15:00 – 15:29:59
Anything outside 09:15:00–15:29:59 is REJECTED — not clipped, not merged, not
scored. There is no block 0 and no block 26.

Why rejected rather than clipped: clipping does not DISCARD an out-of-session
row, it MERGES it. A 15:30:08 snapshot clipped into the last block would be
scored as an in-session reading.

The archiver's gate (`sql_from_open_gate`) is a different rule on purpose: a
floor at 09:15 with no ceiling, so the post-close rows survive into the archive.

THE TEST THAT MATTERS MOST:
  * test_out_of_session_snapshot_mutates_no_thesis — asserts the ABSENCE of a
    write. The gate sits at the top of _calculate_snapshot_scores because thesis
    writes happen partway down; a gate placed lower would still return None and
    look correct, while having already opened or strengthened a thesis.

Pure: no database, no market data, no market hours. Safe to run at any time.

Run:  venv/bin/python -m pytest tests/test_time_blocks.py -q
"""

import os
import sqlite3
import sys
from datetime import datetime, timedelta

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from market.timeblocks import (  # noqa: E402
    SESSION_LAST_MINUTE, SESSION_OPEN_MINUTE, TIME_BLOCK_COUNT,
    TIME_BLOCK_MINUTES, sql_from_open_gate, time_block,
)

D = "2026-08-03T"          # a Monday

# (timestamp, expected block or None) — the exact contract
BOUNDARIES = [
    (D + "00:00:00", None),
    (D + "08:00:00", None),
    (D + "09:00:00", None),
    (D + "09:10:00", None),   # the old SQL/Python divergence lived here
    (D + "09:14:59", None),
    (D + "09:15:00", 1),      # session opens — first instant is block 1
    (D + "09:29:59", 1),
    (D + "09:30:00", 2),
    (D + "12:00:00", 12),
    (D + "15:14:59", 24),
    (D + "15:15:00", 25),     # last block opens
    (D + "15:29:59", 25),
    (D + "15:30:00", None),   # session closed — rejected
    (D + "15:30:08", None),   # real: collection cycles finish past the close
    (D + "15:45:00", None),
    (D + "23:59:59", None),
]


# ------------------------------------------------------------------ constants

def test_session_constants():
    assert SESSION_OPEN_MINUTE == 9 * 60 + 15      # 09:15
    assert SESSION_LAST_MINUTE == 15 * 60 + 29     # 15:29 — 15:30 is OUT
    assert TIME_BLOCK_MINUTES == 15
    assert TIME_BLOCK_COUNT == 25
    span = SESSION_LAST_MINUTE - SESSION_OPEN_MINUTE + 1
    assert span == TIME_BLOCK_COUNT * TIME_BLOCK_MINUTES   # 375 minutes exactly


# ----------------------------------------------------------------- boundaries

@pytest.mark.parametrize("ts,expected", BOUNDARIES)
def test_boundaries(ts, expected):
    assert time_block(ts) == expected


def test_seconds_are_irrelevant_within_a_block():
    """09:15:00 and 09:29:59 are the same block; the next second is the next."""
    assert time_block(D + "09:15:00") == time_block(D + "09:29:59") == 1
    assert time_block(D + "09:30:00") == 2


def test_full_day_sweep_yields_exactly_one_to_twentyfive():
    """No zero, no negative, no overflow — across every second-ish of the day."""
    seen = set()
    t = datetime(2026, 8, 3, 0, 0, 0)
    end = t + timedelta(days=1)
    while t < end:
        b = time_block(t.isoformat())
        if b is not None:
            seen.add(b)
        t += timedelta(seconds=17)
    assert seen == set(range(1, TIME_BLOCK_COUNT + 1))
    assert 0 not in seen


def test_every_in_session_minute_maps_to_a_block_and_every_other_does_not():
    for minute in range(0, 24 * 60):
        ts = f"{D}{minute // 60:02d}:{minute % 60:02d}:30"
        b = time_block(ts)
        in_session = SESSION_OPEN_MINUTE <= minute <= SESSION_LAST_MINUTE
        assert (b is not None) == in_session, ts
        if b is not None:
            assert 1 <= b <= TIME_BLOCK_COUNT


# =================================================================
# THE ARCHIVER'S GATE — SQL
# =================================================================

def test_sql_from_open_gate_is_a_floor_not_a_window():
    """
    The archiver's gate (2026-11-16): the session's floor WITHOUT its ceiling.
    It admits 09:15:00 and everything after it — including the post-close rows
    the daily full cycle writes, which belong to no block — and refuses every
    row stamped before 09:15:00.
    """
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (ts TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)", [(ts,) for ts, _ in BOUNDARIES])
    kept = [r[0] for r in conn.execute(
        f"SELECT ts FROM t WHERE {sql_from_open_gate('ts')}").fetchall()]
    conn.close()

    assert set(kept) == {ts for ts, _ in BOUNDARIES if ts >= D + "09:15:00"}
    assert D + "15:30:08" in kept and D + "15:45:00" in kept, \
        "the post-close rows are refused — a ceiling is back on the archiver's gate"
    assert D + "09:14:59" not in kept and D + "09:15:00" in kept


# =================================================================
# THE GATE — behavioural
# =================================================================

class _Exploding:
    """Any attribute access is a test failure."""
    def __getattr__(self, name):
        raise AssertionError(
            f"thesis_store.{name} was reached for an out-of-session snapshot — "
            "the session gate is placed too low in _calculate_snapshot_scores"
        )


def test_out_of_session_snapshot_mutates_no_thesis(monkeypatch):
    """
    The gate must fire BEFORE any thesis work.

    _calc_shift_conviction -> _process_shift_for_side opens, strengthens and reverses
    theses partway down _calculate_snapshot_scores. A gate placed at the old
    time-block site — below that — would advance thesis state and THEN discard
    the score row, leaving a story opened with nothing recording it. Returning
    None is not enough; nothing may be written on the way out.
    """
    from calc import oi

    calc = oi.ComponentCalculator.__new__(oi.ComponentCalculator)  # no __init__, no DB
    monkeypatch.setattr(oi, "thesis_store", _Exploding())

    curr = pd.DataFrame({"timestamp": [D + "15:30:08"]})
    prev = pd.DataFrame({"timestamp": [D + "15:29:50"]})

    assert calc._calculate_snapshot_scores(
        prev, curr, "asset_1_NSE_EQ", "2026-08-25") is None


def test_in_session_snapshot_is_not_rejected_by_the_gate(monkeypatch):
    """
    Guards the opposite error: a gate that rejects everything would make the
    test above pass for the wrong reason. An in-session timestamp must get past
    the gate and reach real work.
    """
    from calc import oi

    calc = oi.ComponentCalculator.__new__(oi.ComponentCalculator)
    reached = {"yes": False}

    def _marker(snapshot):
        reached["yes"] = True
        raise RuntimeError("stop here — we only care that the gate let us through")

    monkeypatch.setattr(calc, "_calc_snapshot_totals", _marker)

    curr = pd.DataFrame({"timestamp": [D + "12:00:00"]})
    prev = pd.DataFrame({"timestamp": [D + "11:59:50"]})

    with pytest.raises(RuntimeError):
        calc._calculate_snapshot_scores(prev, curr, "asset_1_NSE_EQ", "2026-08-25")
    assert reached["yes"], "the gate rejected an in-session snapshot"
