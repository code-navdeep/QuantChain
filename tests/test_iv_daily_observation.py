"""
Which row of a day becomes THE daily observation, and which days count at all.

Every lookback in `iv_calculator` — the spread cascade and the VoVol cascade
alike — is built from one observation per day. Two properties decide which:

  * **The latest row of the day stamped at or after 15:00:00**, with no ceiling
    — not MAX(timestamp). Since 2026-11-16 the full cycle the IV layer computes
    on arrives AFTER the close (~15:30 to ~15:52), so that row is the post-close
    one; an in-session row from blocks 24-25 still counts on a day the post-close
    cycle failed for an asset. MAX is whatever the collection happened to produce
    last: usually the post-close row, but 14:50 or 11:50 on a day collection
    stopped early. IV has a pronounced intraday profile, so an observation time
    that wanders by hours injects noise into the series the whole cascade is
    measured against.

  * **Strictly BEFORE `as_of_date`.** This calculator writes a row per snapshot,
    so `<=` let today's own earlier readings into the baseline today is scored
    against — and under INSERT OR REPLACE a re-run found the row it had just
    written, making backfill non-idempotent.

`test_the_post_close_row_is_the_observation` is the one to keep. The window was
"blocks 24-25" until 2026-11-16 — a CEILING at 15:29:59 — and under it the
post-close row lost to an earlier in-session one from a different cycle, or the
day was skipped outright. A block-based window cannot admit a post-close row at
all: there is no block 26, by design.

Every database is built under tmp_path. No production database is touched.

Run:  venv/bin/python -m pytest tests/test_iv_daily_observation.py -q
"""
import math
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from calc import iv_calculator  # noqa: E402
from calc.iv_calculator import IVCalculator, OBSERVATION_FROM_MINUTE  # noqa: E402

SYMBOL = 'asset_1_NSE_EQ'
RV_COL = iv_calculator.SPREAD_RV_COLUMN   # the tenor-matched RV, `rv_25`
RV = 15.0

# 26 distinct dates. Nothing here depends on weekday — the queries compare dates
# as strings and gate on time-of-day only.
DAYS = [f"2026-07-{d:02d}" for d in range(1, 27)]
AS_OF = "2026-08-01"

# Rows are (time, call_iv). The spread is log(call_iv / RV).
POST_CLOSE = ("15:35:00", 20.0)      # the post-close cycle's row — THE observation
IN_25 = ("15:20:00", 25.0)           # block 25: in the window, but earlier
IN_24 = ("15:05:00", 25.0)           # block 24: the fallback case
BEFORE_WINDOW = ("14:59:59", 99.0)   # one second early; must never be chosen
MIDDAY = ("11:50:00", 30.0)          # day must be skipped entirely


def _sp(iv, rv=RV):
    """The spread these fixtures produce — log(IV/RV), same as iv_rules."""
    return math.log(iv / rv)


@pytest.fixture
def calc(tmp_path):
    c = IVCalculator(source_db=str(tmp_path / "options_database.db"),
                     iv_signals_db=str(tmp_path / "iv_signals.db"),
                     historical_db=str(tmp_path / "historical.db"))
    c._init_iv_signals_database()
    return c


def _insert(calc, rows):
    """rows: iterable of (date, time, call_iv)."""
    conn = sqlite3.connect(calc.iv_signals_db)
    for day, hhmmss, iv in rows:
        conn.execute(
            f"INSERT INTO iv_signals (underlying_symbol, timestamp, call_iv, "
            f"put_iv, {RV_COL}) VALUES (?, ?, ?, ?, ?)",
            (SYMBOL, f"{day}T{hhmmss}.000000", iv, iv, RV))
    conn.commit()
    conn.close()


def _standard_history(extra_per_day=(IN_25, MIDDAY), window_row=POST_CLOSE):
    """One observation row per day, plus whatever decoration is asked for. The
    default decoration is an EARLIER in-window row and a midday one — the
    post-close row must beat both."""
    rows = []
    for day in DAYS[:24]:
        rows.append((day, window_row[0], window_row[1]))
        for t, iv in extra_per_day:
            rows.append((day, t, iv))
    return rows


def _spread_stats(calc, rows, as_of=AS_OF, lookback=24):
    _insert(calc, rows)
    return calc._compute_spread_stats(
        SYMBOL, 'CE', lookback, RV_COL, as_of_date=as_of)


# ============================================================================
# ⚠ Which ROW of a day wins
# ============================================================================
def test_the_post_close_row_is_the_observation(calc):
    """
    ⚠ THE ONE TO KEEP. 15:35 is after the close and it must WIN over 15:20.

    Since 2026-11-16 the three-expiry cycle the IV layer computes on is fetched
    once a day, after the window closes, so the post-close row IS the day's
    observation. Under the old blocks-24-25 ceiling it lost to the 15:20 row —
    a reading from a different cycle — and that is what this discriminates:
    the ceiling gives log(25/15), the correct rule log(20/15).
    """
    scale, location, count = _spread_stats(calc, _standard_history())

    assert count == 24
    assert location == pytest.approx(_sp(20.0)), (
        f"location {location} — the post-close rows are not being selected")
    # Every day gives the same spread, so the MAD is zero and there is no scale.
    # None rather than 0.0: a flat window yields no reading, it does not yield a
    # denominator of zero.
    assert scale is None


def test_the_LATEST_row_from_fifteen_hundred_wins(calc):
    """
    From 15:00 onward it is the latest that counts, not the first, and there is
    no ceiling — 15:52 is deep inside the post-close cycle and still counts.

    Three distinguishable outcomes, so this discriminates in both directions:
    picking the earliest in-window row gives log(25/15), the old 15:29:59
    ceiling gives log(22/15), and only the correct rule gives log(20/15).
    """
    rows = []
    for day in DAYS[:24]:
        rows.append((day, "15:02:00", 25.0))    # block 24, earliest in window
        rows.append((day, "15:26:00", 22.0))    # block 25, latest IN SESSION
        rows.append((day, "15:52:00", 20.0))    # post-close, latest of the day
    scale, location, count = _spread_stats(calc, rows)

    assert count == 24
    assert location == pytest.approx(_sp(20.0))


# ============================================================================
# ⚠ Which DAYS count
# ============================================================================
def test_a_day_with_nothing_from_fifteen_hundred_is_skipped(calc):
    """
    Skipped, not substituted. A midday-only day has no valid EOD observation,
    and falling back to it would put a reading from a different intraday regime
    into the series.
    """
    rows = _standard_history()
    for day in DAYS[24:26]:                     # two extra days, midday only
        rows.append((day, MIDDAY[0], MIDDAY[1]))
    scale, location, count = _spread_stats(calc, rows, lookback=26)

    assert count == 24, "the midday-only days are being counted"
    assert location == pytest.approx(_sp(20.0))


def test_block_24_alone_is_enough_to_count_a_day(calc):
    """
    The fallback case. On a day the post-close cycle fails for an asset, a full
    cycle that happened to land at 15:05 — block 24, in session — still counts.
    That is why the window opens at 15:00 rather than at the close. Every day
    here has its only row from 15:00 at 15:05; under a close-onward rule every
    one is skipped and the count collapses to zero.
    """
    scale, location, count = _spread_stats(
        calc, _standard_history(extra_per_day=(MIDDAY,), window_row=IN_24))

    assert count == 24
    assert location == pytest.approx(_sp(25.0))


def test_the_window_opens_at_fifteen_hundred(calc):
    """
    The floor, to the second: 15:00:00 is in, 14:59:59 is out. Two extra days
    carrying only a 14:59:59 row must be skipped, and the 24 days whose row sits
    exactly on 15:00:00 must all count.
    """
    assert OBSERVATION_FROM_MINUTE == 15 * 60

    rows = _standard_history(extra_per_day=(), window_row=("15:00:00", 20.0))
    for day in DAYS[24:26]:
        rows.append((day, BEFORE_WINDOW[0], BEFORE_WINDOW[1]))
    scale, location, count = _spread_stats(calc, rows, lookback=26)

    assert count == 24, "a 14:59:59 row is being counted as an observation"
    assert location == pytest.approx(_sp(20.0))


# ============================================================================
# ⚠ Strictly before as_of_date
# ============================================================================
def test_todays_own_rows_are_excluded(calc):
    """
    ⚠ `<` not `<=`. A row dated as_of_date is today's, and today must not appear
    in the baseline today is measured against. This calculator writes a row per
    snapshot, so under `<=` an afternoon re-score would find its own morning
    readings — and INSERT OR REPLACE made a backfill re-run find the row it had
    just written.
    """
    rows = _standard_history()
    rows.append((AS_OF, POST_CLOSE[0], 900.0))  # absurd spread, dated as_of
    scale, location, count = _spread_stats(calc, rows, lookback=25)

    assert count == 24, "a row dated as_of_date leaked into the baseline"
    assert location == pytest.approx(_sp(20.0))


# ============================================================================
# ⚠ VoVol reads the same daily series
# ============================================================================
def test_vovol_uses_the_same_window(calc):
    """
    If only the spread cascade moved, the two would sample different days out of
    one table with nothing raised.

    ⚠ The observation IV must VARY here. An earlier draft held it constant while
    the decoy rows were also constant, so the VoVol was 0 whichever series was
    read — it asserted a true number about the wrong data and passed with the
    window disabled. Now the post-close series alternates while the earlier
    in-session series is flat, so correct gives a real number and the old
    15:29:59 ceiling — which reads the 15:20 rows — gives 0.

    ⚠ The magnitude is in LOG units. VoVol became std(Δ log IV) at the tenor
    change, so alternating 20 and 24 gives |Δ log IV| = log(1.2) ≈ 0.182 and a
    VoVol near 0.186 — not the ≈4 the raw-difference form produced. The
    threshold moved with it.
    """
    rows = []
    for i, day in enumerate(DAYS[:24]):
        rows.append((day, POST_CLOSE[0], 20.0 if i % 2 == 0 else 24.0))
        rows.append((day, IN_25[0], 99.0))             # flat, must not be read
    _insert(calc, rows)

    vvol, count = calc._compute_vvol(SYMBOL, 'CE', 23, as_of_date=AS_OF)

    assert count == 23, f"VoVol saw {count + 1} days, expected 24"
    assert vvol > 0.1, (
        f"vvol {vvol} — a flat series means the 15:20 rows are being read")
    assert vvol == pytest.approx(math.log(24 / 20), rel=0.05), (
        f"vvol {vvol} is not the log-difference magnitude — is this std(ΔIV)?")
