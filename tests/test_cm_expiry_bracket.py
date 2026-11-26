"""
The CM EXPIRY bracket — which two expiries are interpolated to the tenor.

⚠ NOT the strike bracket. `tests/test_iv_extraction.py` covers
`_get_bracket_strikes`, which picks two STRIKES around spot. This file covers
`_run_cm_pipeline`'s choice of two EXPIRIES around the tenor. Different bracket,
different dimension, similar name — and that similarity is part of why the
expiry one went untested for the whole rework.

Until this file existed, `_run_cm_pipeline`'s body had NEVER been executed by any
test. The suite's only mention of it monkeypatches it away
(`test_cycle_buffer.py`), so 714 tests passed over a defect that made the tenor
change inert.

⚠ THE DEFECT THIS PINS. The selector tested a hardcoded `22` while the weights
used `CM_TENOR_DAYS = 25`. Two consequences, and one change closes both:

  1. The tenor move bought nothing. The bracket needs an expiry at or below the
     tenor, and the front month is the shortest thing collected, so extra
     expiries cannot supply one. Front month at 22-25 DTE -> no T1 -> no row for
     ANY asset that day. Measured from data/holidays.txt: 12 such sessions in
     2026 at an effective tenor of 22, against 0 at 25 with the inclusive T1
     bound this file also pins.
  2. Mixing a 22-selection with 25-weighting makes w1 negative whenever T2 lands
     between the two — extrapolation past T2 presented as an interpolated CM
     reading. Guarded only where the variance goes fully negative, so the
     range in between is a silently wrong number.

Both vanish when the selector and the weights read ONE constant: T1 < tenor < T2
forces w1, w2 into (0, 1) by construction.

Builds throwaway databases under tmp_path. No production database is touched.

Run:  venv/bin/python -m pytest tests/test_cm_expiry_bracket.py -q
"""
import os
import sqlite3
import sys
from datetime import date, timedelta

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from analytics.temporal import count_trading_days  # noqa: E402
from calc.iv_calculator import CM_TENOR_DAYS, IVCalculator  # noqa: E402
from market.market_calendar import load_holidays  # noqa: E402

# The production holiday file — the same set `_run_cm_pipeline` reads, so the
# fixtures below land on the dates the calculator will actually see.
HOLIDAYS = load_holidays()

SPOT = 1000.0
STRIKE_BELOW, STRIKE_ABOVE = 990.0, 1010.0


# ============================================================================
# Fixtures
# ============================================================================
@pytest.fixture
def calc(tmp_path):
    """A calculator wired entirely to tmp_path, with enough RV history to run."""
    src = str(tmp_path / "options_database.db")
    with sqlite3.connect(src) as c:
        c.execute("CREATE TABLE options_data (underlying_symbol TEXT)")

    hist = str(tmp_path / "historical.db")
    with sqlite3.connect(hist) as c:
        # ⚠ `expiry` IS REQUIRED even though nothing here reads it. The RV query
        # selects MIN(expiry) to pin WHICH row a date's price comes from — a real
        # (symbol, date) group holds one row per expiry and their spots differ by
        # seconds of sweep time. Drop the column and every test in this file dies
        # with `no such column: expiry`, which is a fixture fault, not a defect in
        # the code under test.
        #
        # ONE expiry for every row, deliberately: the selection is then
        # unambiguous and these tests keep measuring the CM bracket rather than
        # the price-selection rule, which is pinned in test_rv_computation.py.
        c.execute("CREATE TABLE daily_snapshots ("
                  "underlying_symbol TEXT, date TEXT, expiry TEXT, "
                  "underlying_price REAL)")
        # min(RV_WINDOWS) + 1 readings are needed before any RV is produced, and
        # the pipeline returns early without rv_25. Prices must VARY or RV is 0.
        #
        # ⚠ JANUARY, so the whole window precedes EVERY as_of date in this file.
        # The RV lookup filters `date <= as_of_date`, so history dated after a
        # test's as_of yields no RV and the pipeline exits BEFORE the bracket —
        # which would make that case pass or fail for a reason unrelated to
        # anything here. The earliest as_of below is 2026-02-24.
        #
        # This has bitten twice. Add a case with an earlier as_of and this date
        # range must move back with it, or the new case silently stops testing
        # the selector.
        rows = [('asset_1_NSE_EQ', f'2026-01-{d:02d}', '2026-01-27',
                 SPOT + (d % 5) * 3.0)
                for d in range(1, 31)]
        c.executemany("INSERT INTO daily_snapshots VALUES (?,?,?,?)", rows)

    c = IVCalculator(source_db=src,
                     iv_signals_db=str(tmp_path / "iv_signals.db"),
                     historical_db=hist)
    c._ensure_initialized()
    return c


def _leg(expiry: str, iv: float) -> list:
    """One expiry's rows: both bracket strikes, both sides, one IV.

    Equal IV on the two strikes means the k=0 interpolation returns exactly that
    value, so the leg's IV is controlled precisely and this file tests the
    EXPIRY bracket rather than accidentally re-testing the strike one.

    Quotes are deliberately tight: at spot 1000 the vol-point gate admits about
    2.4 rupees of spread, and a rejected quote would empty the leg and make
    every assertion here vacuous.
    """
    return [{'strike': k, 'option_type': side, 'iv': iv,
             'bid_price': 99.9, 'ask_price': 100.1, 'last_price': 100.0,
             'expiry': expiry, 'underlying_price': SPOT,
             'timestamp': None}
            for k in (STRIKE_BELOW, STRIKE_ABOVE)
            for side in ('CE', 'PE')]


def _frame(as_of: str, legs: dict) -> pd.DataFrame:
    """legs: {expiry_str: iv}."""
    rows = []
    for expiry, iv in legs.items():
        rows.extend(_leg(expiry, iv))
    df = pd.DataFrame(rows)
    df['timestamp'] = f'{as_of}T10:00:00.000000'
    return df


def _rows_written(calc) -> list:
    with sqlite3.connect(calc.iv_signals_db) as c:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in
                c.execute("SELECT * FROM iv_signals").fetchall()]


def _expiry_at_dte(as_of: date, target: int) -> str:
    """A real calendar date exactly `target` trading days after as_of.

    Real dates, because the counter is fed the production holiday file and DTE
    is what the selector keys on. Searching rather than hardcoding keeps the
    fixture correct if holidays.txt changes.
    """
    d = as_of
    while count_trading_days(as_of, d, HOLIDAYS) < target:
        d += timedelta(days=1)
    assert count_trading_days(as_of, d, HOLIDAYS) == target
    return d.isoformat()


# ============================================================================
# ⚠ 1. The dead band — the 12 sessions the tenor move was supposed to buy back
#      (front month at 22-25 DTE: no T1 under `< 22`, hence no row for any asset)
# ============================================================================
@pytest.mark.parametrize('as_of,front', [
    ('2026-08-25', '2026-09-29'),   # expiry day: the dying contract is dropped
    ('2026-08-26', '2026-09-29'),
    ('2026-08-27', '2026-09-29'),
    ('2026-05-26', '2026-06-30'),   # a second, independent five-week cycle
    ('2026-05-27', '2026-06-30'),
    ('2026-02-24', '2026-03-31'),   # front month at EXACTLY the tenor
])
def test_a_front_month_inside_the_dead_band_still_produces_a_row(calc, as_of, front):
    """
    ⚠ THE ONE TO KEEP. Real dates, from the real 2026 expiry calendar.

    These are six of the twelve sessions lost at an effective tenor of 22. On
    each, the front month sits at 22-25 DTE: past the old selector's `< 22`, so
    no T1 was found and NO IV ROW WAS WRITTEN FOR ANY ASSET. Three of them are
    the days immediately after the 2026-08-25 roll.

    The last case is the one the INCLUSIVE lower bound recovers: on 2026-02-24
    the front month is at exactly 25 DTE, which a strict `<` rejects from the T1
    leg while nothing shorter exists. With `<=` the band closes at the top and
    2026 loses no sessions at all.

    Self-validating, in the manner of test_temporal.py's weekday assertions: it
    asserts the front month really is in the dead band before concluding
    anything, so a holiday-file change that moved these dates out of the band
    would fail loudly here rather than quietly stop testing the defect.
    """
    front_dte = count_trading_days(date.fromisoformat(as_of),
                                   date.fromisoformat(front), HOLIDAYS)

    assert 22 <= front_dte <= CM_TENOR_DAYS, (
        f"fixture no longer exercises the dead band: front month is {front_dte} "
        f"DTE on {as_of}; the band is [22, {CM_TENOR_DAYS}]")

    # Three real expiries: the front month plus the two behind it.
    legs = {front: 30.0,
            _expiry_at_dte(date.fromisoformat(as_of), front_dte + 20): 28.0,
            _expiry_at_dte(date.fromisoformat(as_of), front_dte + 40): 27.0}

    calc._run_cm_pipeline(_frame(as_of, legs), 'asset_1_NSE_EQ', as_of)

    rows = _rows_written(calc)
    assert len(rows) == 1, (
        f"no IV row written on {as_of} with the front month at {front_dte} DTE — "
        f"the CM bracket selector is not using the tenor")
    assert rows[0]['call_iv'] is not None
    assert rows[0]['put_iv'] is not None


def test_a_front_month_below_the_band_was_never_affected(calc):
    """
    The control. Well inside the old selector's range, so it wrote a row before
    the fix and must still write one. Without this, a selector that simply
    accepted everything would satisfy the test above.
    """
    as_of = '2026-09-10'
    legs = {_expiry_at_dte(date.fromisoformat(as_of), 12): 30.0,
            _expiry_at_dte(date.fromisoformat(as_of), 32): 28.0}

    calc._run_cm_pipeline(_frame(as_of, legs), 'asset_1_NSE_EQ', as_of)
    assert len(_rows_written(calc)) == 1


def test_no_bracket_at_all_still_writes_nothing(calc):
    """
    The refusal must survive. Every expiry beyond the tenor means no T1, and the
    correct response is no row — not a fabricated reading from the two nearest
    contracts. Fixing the constant must not turn the guard off.
    """
    as_of = '2026-09-10'
    legs = {_expiry_at_dte(date.fromisoformat(as_of), CM_TENOR_DAYS + 5): 30.0,
            _expiry_at_dte(date.fromisoformat(as_of), CM_TENOR_DAYS + 25): 28.0}

    calc._run_cm_pipeline(_frame(as_of, legs), 'asset_1_NSE_EQ', as_of)
    assert _rows_written(calc) == []


# ============================================================================
# ⚠ 2. An expiry AT the tenor — and the asymmetry that makes it work
# ============================================================================
def test_an_expiry_at_exactly_the_tenor_is_used_as_T1(calc):
    """
    ⚠ THIS IS ALSO THE ASYMMETRY GUARD. Only the T1 bound is inclusive.

    Make T2 inclusive as well — the obvious tidy-up, since the asymmetry looks
    like an oversight — and an expiry at exactly the tenor is selected as BOTH
    legs. Then T2 - T1 == 0, w1 raises ZeroDivisionError, the method's broad
    `except` swallows it, and NO ROW is written. That failure looks exactly like
    the blackout this whole file exists to prevent, and it would be logged as a
    generic pipeline error. Verified over the 2026-27 calendar: 24 such clashes
    if symmetrised, 0 with T1-only.

    So asserting a row IS written here is what catches the symmetric form.

    The value assertion is the feature: with T1 at the tenor, w1 = 1 and w2 = 0,
    so the result is that leg's IV EXACTLY. Not an approximation that happens to
    be close — interpolation exists to estimate the tenor-day IV from two
    neighbours, and when a contract sits on the tenor there is nothing to
    estimate. The T2 leg is deliberately given a very different IV so that any
    weight leaking onto it would move the answer.
    """
    as_of = '2026-09-10'
    d = date.fromisoformat(as_of)
    legs = {_expiry_at_dte(d, CM_TENOR_DAYS): 31.7,
            _expiry_at_dte(d, CM_TENOR_DAYS + 20): 24.0}

    calc._run_cm_pipeline(_frame(as_of, legs), 'asset_1_NSE_EQ', as_of)

    rows = _rows_written(calc)
    assert len(rows) == 1, (
        "no row written for an expiry sitting exactly on the tenor — either the "
        "T1 bound is strict, or BOTH bounds are inclusive and T2 - T1 == 0 "
        "raised ZeroDivisionError into the broad except")
    assert rows[0]['call_iv'] == pytest.approx(31.7, abs=1e-6), (
        "an expiry at exactly the tenor must be returned as-is; weight leaked "
        "onto the T2 leg")


def test_a_NON_front_expiry_at_the_tenor_wins_the_T1_leg(calc):
    """
    The frequent case, and the one no row-count test can see.

    T1 takes the LARGEST DTE at or below the tenor — any expiry, not just the
    front month. Measured over the real 2026 calendar, 12 sessions have some
    tracked expiry at exactly 25 DTE and only ONE of them is the front month.
    On the other 11 a row was already being written, from a worse bracket:

        2026-08-24  tracked=[1, 25, 43]   strict picks T1=1   inclusive picks 25

    Interpolating the 25-day IV from a ONE-day contract and a 43-day one, when
    the 25-day contract is right there. Both rules write a row, so only the
    VALUE distinguishes them — which is why this needs its own test rather than
    being folded into the dead-band cases above.
    """
    as_of = '2026-09-10'
    d = date.fromisoformat(as_of)
    legs = {_expiry_at_dte(d, 1): 55.0,                    # near-expiry, wild IV
            _expiry_at_dte(d, CM_TENOR_DAYS): 31.7,        # the exact tenor
            _expiry_at_dte(d, CM_TENOR_DAYS + 18): 24.0}

    calc._run_cm_pipeline(_frame(as_of, legs), 'asset_1_NSE_EQ', as_of)

    rows = _rows_written(calc)
    assert len(rows) == 1
    assert rows[0]['call_iv'] == pytest.approx(31.7, abs=1e-6), (
        f"got {rows[0]['call_iv']:.4f} — T1 fell back to the 1-day contract "
        f"instead of the expiry sitting exactly on the tenor")


# ============================================================================
# ⚠ 3. Interpolation, never extrapolation
# ============================================================================
def test_the_cm_reading_lies_between_its_two_legs(calc):
    """
    ⚠ The latent half of the defect, and the guard for when weeklies return.

    DTEs {21, 24, 26} is the discriminating fixture:

        broken (<22 / >22):  T1=21, T2=24  ->  w1 = -1/3   EXTRAPOLATION
        fixed  (<25 / >25):  T1=24, T2=26  ->  w1 = +1/2   interpolation

    With legs at 21->20%, 24->30%, 26->30% the broken selector returns 32.25% —
    ABOVE both of its legs, which is what extrapolation means and what no
    constant-maturity reading may ever be. The fixed one returns exactly 30%.

    ⚠ A FLAT TERM STRUCTURE CANNOT DISCRIMINATE HERE. T1*w1 + T2*w2 == tenor
    identically, so a flat sigma comes back as sigma whatever the weights —
    including negative ones. The legs MUST differ or this test is vacuous.

    Not reachable on the current monthly-only roster: the smallest 2026 gap
    between consecutive expiries is 18 trading days and this needs 3. It becomes
    reachable the moment weekly expiries are restored, which is why it is pinned
    now rather than when they come back.
    """
    as_of = '2026-09-10'
    d = date.fromisoformat(as_of)
    legs = {_expiry_at_dte(d, 21): 20.0,
            _expiry_at_dte(d, 24): 30.0,
            _expiry_at_dte(d, 26): 30.0}

    calc._run_cm_pipeline(_frame(as_of, legs), 'asset_1_NSE_EQ', as_of)

    rows = _rows_written(calc)
    assert len(rows) == 1, "no row written — cannot judge the weights"

    lo, hi = min(legs.values()), max(legs.values())
    for side in ('call_iv', 'put_iv'):
        assert lo <= rows[0][side] <= hi, (
            f"{side}={rows[0][side]:.4f} lies outside its legs [{lo}, {hi}] — "
            f"the weights are extrapolating, so the selector and the weighting "
            f"are not using the same tenor")


def test_a_flat_term_structure_is_returned_unchanged(calc):
    """
    The identity that makes the test above need sloped legs, asserted directly
    so nobody 'simplifies' that fixture to a flat one: T1*w1 + T2*w2 == tenor,
    so a flat surface interpolates to itself no matter which bracket is chosen.
    """
    as_of = '2026-09-10'
    d = date.fromisoformat(as_of)
    legs = {_expiry_at_dte(d, 21): 30.0, _expiry_at_dte(d, 26): 30.0}

    calc._run_cm_pipeline(_frame(as_of, legs), 'asset_1_NSE_EQ', as_of)

    rows = _rows_written(calc)
    assert len(rows) == 1
    assert rows[0]['call_iv'] == pytest.approx(30.0, abs=1e-6)
