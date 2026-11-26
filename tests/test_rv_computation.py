"""
Realized volatility — the arithmetic itself.

⚠ WHY THIS FILE EXISTS: THE FUNCTION HAD NO TEST AT ALL.

`IVCalculator._calculate_realized_volatility` has exactly ONE production call
site (in `_run_cm_pipeline`) and, before this file, zero test call sites. Six
test files mention RV — `test_iv_tiers.py`, `test_iv_daily_observation.py`,
`test_iv_display.py`, `test_iv_rules.py`, `test_cm_expiry_bracket.py`,
`test_tier_selector.py` — and every one of them HANDS the calculator a
ready-made `rv_by_window` dict. They test what happens downstream of RV. Nothing
tested RV.

That matters more than an ordinary coverage gap, because RV is the denominator
of the only quantity this whole layer produces: the spread is `log(IV / RV)`, so
an RV that is wrong by a factor makes every asset look uniformly cheap or
uniformly expensive, at every tier, for ever — a plausible number with nothing
raised anywhere.

It also could not have been caught by running the system. `rv_25` needs 26 daily
closing prices, so on a fresh install the function returns no number at all until
26 trading days have been archived.

WHAT IS PINNED, and why each one is here:

  * two EXACT values, computed by hand in the docstrings rather than by
    re-implementing the formula beside it — a test that recomputes the thing it
    is testing only proves numpy agrees with numpy;
  * the 26-price floor, from both sides;
  * that the window takes the NEWEST prices. This is the one a careless test
    misses: `std` is invariant under reversing the whole series, because
    reversing negates every log return and `std(-x) == std(x)`. So feeding the
    prices in backwards produces the IDENTICAL number and proves nothing. The
    ordering only becomes observable when there are MORE prices than the window
    needs, and the two ends of the series differ — which is what
    `test_it_takes_the_NEWEST_prices_not_the_oldest` sets up;
  * the `as_of_date` ceiling, which is what stops a backfill computing a past
    day's RV from prices that had not happened yet;
  * a missing `historical.db` degrading rather than raising.

Every fixture seeds ONE expiry per date, deliberately. `daily_snapshots` keys on
`(underlying_symbol, date, expiry, strike, option_type)`, so a real archive holds
several expiries per date and the production query picks between them; that is a
separate question about WHICH row is selected. Keeping one expiry here means this
file pins the arithmetic alone and stays valid however that is settled.

Every database is built under tmp_path. No production database is touched, and
no market data is read.

Run:  venv/bin/python -m pytest tests/test_rv_computation.py -q
"""
import math
import os
import sqlite3
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from calc.iv_calculator import IVCalculator, RV_WINDOWS  # noqa: E402

SYMBOL = 'asset_1_NSE_EQ'
OTHER = 'asset_2_NSE_EQ'
EXPIRY = '2026-12-29'
START = date(2026, 1, 5)

# The real DDL, copied from data/historical.db so a schema change here fails
# loudly rather than letting the test drift away from what the writer produces.
DAILY_SNAPSHOTS_DDL = """
CREATE TABLE daily_snapshots (
    date TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    symbol TEXT NOT NULL,
    strike REAL NOT NULL,
    option_type TEXT NOT NULL,
    expiry TEXT NOT NULL,
    last_price REAL,
    bid_price REAL,
    ask_price REAL,
    volume INTEGER,
    oi INTEGER,
    previous_oi INTEGER,
    daily_oi_change INTEGER,
    iv REAL,
    delta REAL,
    gamma REAL,
    theta REAL,
    vega REAL,
    underlying_price REAL,
    underlying_symbol TEXT NOT NULL,
    PRIMARY KEY (underlying_symbol, date, expiry, strike, option_type)
)
"""


def _dates(n):
    """n consecutive calendar dates, oldest first.

    Calendar days, not trading days, on purpose: the query orders by `date` and
    takes the last N rows. It has no calendar of its own and must not grow one —
    the trading-day question belongs to whoever writes daily_snapshots.
    """
    return [(START + timedelta(days=i)).isoformat() for i in range(n)]


def _seed(path, prices, symbol=SYMBOL, expiry=EXPIRY):
    """One row per date, one expiry, ascending in time."""
    conn = sqlite3.connect(path)
    try:
        conn.execute("SELECT name FROM sqlite_master WHERE name='daily_snapshots'")
        if conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name='daily_snapshots'"
        ).fetchone()[0] == 0:
            conn.execute(DAILY_SNAPSHOTS_DDL)
        for d, px in zip(_dates(len(prices)), prices):
            conn.execute(
                "INSERT INTO daily_snapshots "
                "(date, timestamp, symbol, strike, option_type, expiry, "
                " underlying_price, underlying_symbol) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (d, f'{d}T15:29:00.000000', 'SYM', 100.0, 'CE', expiry,
                 float(px), symbol),
            )
        conn.commit()
    finally:
        conn.close()


def _calc(tmp_path, prices=None, **seed_kwargs):
    hist = str(tmp_path / "historical.db")
    if prices is not None:
        _seed(hist, prices, **seed_kwargs)
    return IVCalculator(source_db=str(tmp_path / "options_database.db"),
                        iv_signals_db=str(tmp_path / "iv_signals.db"),
                        historical_db=hist)


def _steady(n, r=0.01, base=100.0):
    """n prices whose every log return is exactly `r`."""
    return [base * math.exp(r * i) for i in range(n)]


def _alternating(n, r=0.01, base=100.0):
    """n prices whose log returns alternate +r, -r, +r, ..."""
    return [base * math.exp(r * (i % 2)) for i in range(n)]


# ============================================================================
# The two exact values
# ============================================================================

def test_a_constant_return_series_has_zero_realized_volatility(tmp_path):
    """
    26 prices growing by exactly 1% per day give 25 IDENTICAL log returns, so the
    sample standard deviation is exactly 0 and RV is exactly 0 — whatever the
    annualisation factor is.

    This is the unarguable one: it needs no hand arithmetic, so it cannot be
    quietly "corrected" to match a broken implementation. It also proves the
    annualisation cannot manufacture a reading out of a flat series.
    """
    calc = _calc(tmp_path, _steady(26))

    rv = calc._calculate_realized_volatility(SYMBOL)

    assert rv[25] == 0.0


def test_the_documented_arithmetic(tmp_path):
    """
    The exact value, computed by hand — NOT by re-running the formula.

    26 prices alternating 100 and 100·e^0.01 give 25 log returns: thirteen of
    +0.01 and twelve of -0.01.

        mean  = (13(0.01) - 12(0.01)) / 25          = 0.0004
        devs  = +0.0096 (x13),  -0.0104 (x12)
        SS    = 13(0.0096)^2 + 12(0.0104)^2
              = 0.00119808 + 0.00129792              = 0.002496
        var   = 0.002496 / 24        (ddof=1)        = 0.000104
        std   = sqrt(0.000104)                       = 0.010198039...
        RV    = std x sqrt(252) x 100                = 16.1888...
        round(RV, 2)                                 = 16.19

    Three separate things fail this if wrong: ddof=0 instead of 1 gives 15.86
    (population variance 0.002496/25 = 0.00009984, std 0.0099920), a missing
    sqrt(252) gives 1.02, and a missing x100 gives 0.16.
    """
    calc = _calc(tmp_path, _alternating(26))

    rv = calc._calculate_realized_volatility(SYMBOL)

    assert rv[25] == 16.19


# ============================================================================
# The 26-price floor, from both sides
# ============================================================================

def test_twenty_five_prices_is_not_enough_for_any_window(tmp_path):
    """
    25 prices give 24 returns, one short of the 25-day window. Every window must
    come back None — never a value computed from too few returns, and never a
    zero, which would read as "measured, no volatility".
    """
    calc = _calc(tmp_path, _alternating(25))

    rv = calc._calculate_realized_volatility(SYMBOL)

    assert all(rv[w] is None for w in RV_WINDOWS)


def test_twenty_six_prices_scores_the_shortest_window_and_only_that_one(tmp_path):
    """
    The counterpart: one more price and the 25-day window fires, while the three
    longer windows stay None. Each window is gated independently, so a short
    history must not leak a value into a tier that has not earned it.
    """
    calc = _calc(tmp_path, _alternating(26))

    rv = calc._calculate_realized_volatility(SYMBOL)

    assert rv[25] is not None
    assert rv[90] is None
    assert rv[180] is None
    assert rv[252] is None


# ============================================================================
# Which end of the series the window takes
# ============================================================================

def test_it_takes_the_NEWEST_prices_not_the_oldest(tmp_path):
    """
    ⚠ THE ONE A NAIVE TEST CANNOT CATCH.

    The query is `ORDER BY date DESC` and the result is reversed with `[::-1]`
    before the window is sliced. Dropping that reversal is invisible to any test
    with exactly `window + 1` prices, because reversing a price series negates
    every log return and `std(-x) == std(x)` — the identical RV comes out.

    It only becomes observable with MORE prices than the window needs. Here
    there are 30: the four oldest swing violently, the newest 26 grow at a
    constant 1%. Taking the newest 26 gives exactly 0.0. Taking the oldest 26
    picks up the swings and cannot.
    """
    prices = [50.0, 200.0, 60.0, 180.0] + _steady(26)

    calc = _calc(tmp_path, prices)

    rv = calc._calculate_realized_volatility(SYMBOL)

    assert rv[25] == 0.0


# ============================================================================
# The backfill ceiling
# ============================================================================

def test_as_of_date_excludes_prices_from_after_that_day(tmp_path):
    """
    Backfilling a past day must compute that day's RV from prices that existed on
    that day. Without the ceiling a replay would score every historical day using
    the future, and would disagree with what the live pass produced at the time.

    26 calm prices up to the ceiling date, then four wild ones after it. Passing
    the ceiling must give the calm answer; ignoring it takes the newest 26, which
    include the wild tail.
    """
    prices = _steady(26) + [500.0, 20.0, 400.0, 30.0]
    calc = _calc(tmp_path, prices)
    ceiling = _dates(30)[25]

    rv = calc._calculate_realized_volatility(SYMBOL, as_of_date=ceiling)

    assert rv[25] == 0.0


def test_without_the_ceiling_the_later_prices_DO_move_it(tmp_path):
    """
    The control for the test above. Same data, no ceiling — the wild tail is now
    inside the newest 26 and the answer must NOT be 0.0.

    Without this, a `_calculate_realized_volatility` that ignored `as_of_date`
    entirely and always returned the calm answer would still pass.
    """
    prices = _steady(26) + [500.0, 20.0, 400.0, 30.0]
    calc = _calc(tmp_path, prices)

    rv = calc._calculate_realized_volatility(SYMBOL)

    assert rv[25] != 0.0


# ============================================================================
# Degradation
# ============================================================================

def test_a_missing_historical_db_yields_all_none_and_does_not_raise(tmp_path):
    """
    `db.connect_ro` RAISES on a missing file by design, so this function guards
    with `os.path.exists` first. A missing archive must cost the IV reading, not
    the whole scoring pass — this runs inside `process_live_snapshot`, which is
    called per snapshot for every asset.
    """
    calc = _calc(tmp_path)   # nothing seeded, so no file exists

    rv = calc._calculate_realized_volatility(SYMBOL)

    assert all(rv[w] is None for w in RV_WINDOWS)


# ============================================================================
# WHICH ROW the price comes from, when a date carries several expiries
# ============================================================================
#
# Every test above seeds ONE expiry per date, so the question cannot arise. A
# real archive holds one row per (symbol, date, expiry): the engine sweeps an
# asset's expiries seconds apart and spot moves between them — 3250.0 against
# 3267.3 on asset_2031 for 2026-08-31, 0.53% across 13 seconds.
#
# The query pins the row with MIN(expiry). These two tests run in OPPOSITE
# directions on purpose: the pair can only pass if the selector follows the
# EXPIRY. One that happened to favour a data shape — the flat series, the
# smaller number, the first row inserted — fails whichever of the two put that
# shape on the far month.

FRONT_EXPIRY = '2026-09-29'
FAR_EXPIRY = '2026-12-29'


def test_the_front_month_price_is_the_one_used(tmp_path):
    """
    Front month carries the constant-return series (RV exactly 0.00); the far
    month carries the alternating one (RV exactly 16.19, pinned above).

    Both expected values are known exactly, so this does not merely assert "not
    the other one" — a wrong pick lands on a specific number we can name.
    """
    hist = str(tmp_path / "historical.db")
    _seed(hist, _steady(26), expiry=FRONT_EXPIRY)
    _seed(hist, _alternating(26), expiry=FAR_EXPIRY)
    calc = IVCalculator(source_db=str(tmp_path / "options_database.db"),
                        iv_signals_db=str(tmp_path / "iv_signals.db"),
                        historical_db=hist)

    rv = calc._calculate_realized_volatility(SYMBOL)

    assert rv[25] == 0.0, "expected the front month's series; 16.19 means the far month won"


def test_it_follows_the_EXPIRY_not_the_shape_of_the_values(tmp_path):
    """
    The same setup with the two series SWAPPED. Now the front month is the
    alternating one, so the answer must flip to 16.19.

    Without this, a selector that always returned the flat series — or the
    lower price, or the first row written — would pass the test above while
    having nothing to do with expiry order.
    """
    hist = str(tmp_path / "historical.db")
    _seed(hist, _alternating(26), expiry=FRONT_EXPIRY)
    _seed(hist, _steady(26), expiry=FAR_EXPIRY)
    calc = IVCalculator(source_db=str(tmp_path / "options_database.db"),
                        iv_signals_db=str(tmp_path / "iv_signals.db"),
                        historical_db=hist)

    rv = calc._calculate_realized_volatility(SYMBOL)

    assert rv[25] == 16.19, "expected the front month's series; 0.0 means the far month won"


def test_several_expiries_on_one_date_still_count_as_ONE_price(tmp_path):
    """
    The GROUP BY must collapse a date's expiries to a single observation.

    Without it, three expiries a day would make 26 calendar days look like 78
    prices — the 25-day window would silently span about nine days of trading
    and every RV in the system would be measuring the wrong horizon.

    25 dates x 2 expiries = 50 rows, which is well past the 26-price floor. It
    must still come back None, because there are only 25 DATES.
    """
    hist = str(tmp_path / "historical.db")
    _seed(hist, _steady(25), expiry=FRONT_EXPIRY)
    _seed(hist, _alternating(25), expiry=FAR_EXPIRY)
    calc = IVCalculator(source_db=str(tmp_path / "options_database.db"),
                        iv_signals_db=str(tmp_path / "iv_signals.db"),
                        historical_db=hist)

    rv = calc._calculate_realized_volatility(SYMBOL)

    assert all(rv[w] is None for w in RV_WINDOWS)


def test_another_symbols_prices_are_not_borrowed(tmp_path):
    """
    The query filters on `underlying_symbol`. With 84 assets in one table, losing
    that filter would pool every instrument's closes into one series and produce
    a number for an asset that has no history of its own.
    """
    hist = str(tmp_path / "historical.db")
    _seed(hist, _steady(40), symbol=OTHER)
    _seed(hist, _steady(10), symbol=SYMBOL)
    calc = IVCalculator(source_db=str(tmp_path / "options_database.db"),
                        iv_signals_db=str(tmp_path / "iv_signals.db"),
                        historical_db=hist)

    rv = calc._calculate_realized_volatility(SYMBOL)

    assert all(rv[w] is None for w in RV_WINDOWS)
