"""
How an IV reading is taken from the two bracket strikes: which quotes are
admitted, and how the two are combined.

Three changes land here together and each fails silently:

  * **Quote quality is measured in VOLATILITY POINTS**, via a derived vega, not
    as a fraction of price. ATM premiums across this roster differ by orders of
    magnitude, so no relative-spread threshold can bind on an index and a
    100-rupee stock at once.
  * **IV is interpolated to k = ln(K/S) = 0**, not averaged. The unweighted mean
    assumes spot sits halfway between the strikes; under skew the error MOVES as
    spot drifts through the ladder, and it lands in the z denominator.
  * **There is no IV filter.** MIN_IV_THRESHOLD truncated the left tail of the
    distribution being z-scored — and UNDERPRICED *is* an anomalously low IV.

`test_the_worked_examples_from_the_documentation` is the one to keep: it pins the
gate against three assets spanning the roster, so a units slip in the vega — the
100x error that silently admits or rejects everything — cannot pass.

Pure functions and hand-built frames. No database is touched.

Run:  venv/bin/python -m pytest tests/test_iv_extraction.py -q
"""
import math
import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from calc.iv_calculator import (IVCalculator, MAX_QUOTE_VOL_POINTS,
                                quote_uncertainty_vol_points)  # noqa: E402

T_YEARS = 25 / 252.0            # the CM tenor, in years
SPOT = 102.0


@pytest.fixture
def calc(tmp_path):
    return IVCalculator(source_db=str(tmp_path / "options_database.db"),
                        iv_signals_db=str(tmp_path / "iv_signals.db"),
                        historical_db=str(tmp_path / "historical.db"))


def _row(strike, iv, bid=None, ask=None, last=None, side='CE'):
    return {'strike': strike, 'option_type': side, 'iv': iv,
            'bid_price': bid, 'ask_price': ask, 'last_price': last}


def _frame(*rows):
    return pd.DataFrame(list(rows))


# ============================================================================
# ⚠ The vol-point gate
# ============================================================================
def test_the_worked_examples_from_the_documentation():
    """
    ⚠ THE ONE TO KEEP. Three assets spanning the roster — an index near 57,000
    quoted 2 rupees wide, a 500-rupee stock quoted 1 rupee wide, a 100-rupee
    stock quoted 0.50 wide — against the values worked out when the quote gate
    was designed.

    A 100x units slip in the vega — per vol point versus per unit sigma — does
    not fail loudly: it silently admits everything or rejects everything. These
    three values are what catch it.
    """
    banknifty = quote_uncertainty_vol_points(bid=999.0, ask=1001.0,
                                             spot=57000.0, t_years=T_YEARS)
    stock_500 = quote_uncertainty_vol_points(bid=18.5, ask=19.5,
                                             spot=500.0, t_years=T_YEARS)
    stock_100 = quote_uncertainty_vol_points(bid=3.5, ask=4.0,
                                             spot=100.0, t_years=T_YEARS)

    assert banknifty == pytest.approx(0.014, abs=0.001)
    assert stock_500 == pytest.approx(0.80, abs=0.01)
    assert stock_100 == pytest.approx(1.99, abs=0.01)


def test_the_threshold_is_two_vol_points_since_2026_11_16():
    """
    The index and the 500-rupee stock were always admitted. The 100-rupee stock's
    0.50 spread (1.99 vol points) was REFUSED at the original 1.0 and is admitted
    at 2.0 — by a hair, which is the point: 2.0 is the error budget's outer line,
    chosen on 2026-11-16 when the single post-close reading made 1.0 cost 6 of 84
    assets their day. A 0.75 spread on the same stock (2.98) is still refused.
    """
    assert MAX_QUOTE_VOL_POINTS == 2.0
    assert quote_uncertainty_vol_points(999.0, 1001.0, 57000.0, T_YEARS) <= MAX_QUOTE_VOL_POINTS
    assert quote_uncertainty_vol_points(18.5, 19.5, 500.0, T_YEARS) <= MAX_QUOTE_VOL_POINTS
    assert quote_uncertainty_vol_points(3.5, 4.0, 100.0, T_YEARS) <= MAX_QUOTE_VOL_POINTS
    assert quote_uncertainty_vol_points(3.5, 4.25, 100.0, T_YEARS) > MAX_QUOTE_VOL_POINTS


def test_it_scales_with_the_spread_and_inversely_with_spot():
    base = quote_uncertainty_vol_points(10.0, 11.0, 500.0, T_YEARS)
    assert quote_uncertainty_vol_points(10.0, 12.0, 500.0, T_YEARS) == pytest.approx(2 * base)
    assert quote_uncertainty_vol_points(10.0, 11.0, 1000.0, T_YEARS) == pytest.approx(base / 2)


def test_a_shorter_tenor_makes_the_same_spread_WORSE():
    """
    vega falls with sqrt(T), so the same rupee spread buys more vol uncertainty
    on a nearer expiry. The gate has to see that.
    """
    near = quote_uncertainty_vol_points(10.0, 11.0, 500.0, 5 / 252.0)
    far = quote_uncertainty_vol_points(10.0, 11.0, 500.0, 50 / 252.0)
    assert near > far
    assert near / far == pytest.approx(math.sqrt(10.0), rel=1e-6)


@pytest.mark.parametrize("bid, ask, spot, t", [
    (None, 11.0, 500.0, T_YEARS), (10.0, None, 500.0, T_YEARS),
    (10.0, 11.0, 0.0, T_YEARS), (10.0, 11.0, 500.0, 0.0),
    (11.0, 10.0, 500.0, T_YEARS),          # crossed quote
])
def test_it_refuses_rather_than_returning_junk(bid, ask, spot, t):
    assert quote_uncertainty_vol_points(bid, ask, spot, t) is None


# ============================================================================
# ⚠ Which quotes are usable
# ============================================================================
def test_a_wide_market_is_rejected_even_at_a_high_price(calc):
    """
    ⚠ What a price floor cannot do. Quoted 0.05 / 30.00 the mid is 15.03 — it
    clears any plausible floor and is meaningless.
    """
    row = _row(100.0, 20.0, bid=0.05, ask=30.0)
    assert calc._quote_is_usable(row, SPOT, T_YEARS) is False


def test_a_tight_market_is_admitted(calc):
    row = _row(100.0, 20.0, bid=4.95, ask=5.05)
    assert calc._quote_is_usable(row, SPOT, T_YEARS) is True


def test_a_missing_quote_is_refused_whatever_the_last_price(calc):
    """
    Until 2026-11-16 a one-sided or absent quote fell back to `last_price >= 1.0`.
    After the close that last trade is hours old: on 2026-11-16's post-close
    snapshot the fallback admitted 142 bracket contracts whose IV sat a median of
    16.3 vol points away from their quoted neighbours'. A contract nobody is
    quoting now contributes nothing, however rich its last trade.
    """
    assert calc._quote_is_usable(_row(100.0, 20.0, last=5.0), SPOT, T_YEARS) is False
    assert calc._quote_is_usable(_row(100.0, 20.0, last=50.0), SPOT, T_YEARS) is False
    assert calc._quote_is_usable(_row(100.0, 20.0, last=0.40), SPOT, T_YEARS) is False


def test_a_zero_quote_is_treated_as_missing(calc):
    """
    A 0 bid is an ABSENT quote, not a spread measured from zero. Treating it as
    a spread would make the widest possible market look like the tightest
    available information — and absent means refused, whatever the last price.
    """
    assert calc._quote_is_usable(_row(100.0, 20.0, bid=0.0, ask=5.0, last=9.0),
                                 SPOT, T_YEARS) is False
    assert calc._quote_is_usable(_row(100.0, 20.0, bid=5.0, ask=0.0, last=9.0),
                                 SPOT, T_YEARS) is False


# ============================================================================
# ⚠ k = 0 interpolation
# ============================================================================
def _tight(strike, iv):
    """A row whose quote always passes, so only the interpolation is under test."""
    return _row(strike, iv, bid=4.99, ask=5.01)


def test_iv_is_interpolated_to_the_money_not_averaged(calc):
    """
    ⚠ Spot at 102 sits nearer 100 than 105, so the answer must lean toward the
    100 strike's IV. The unweighted mean is 25.0 and is wrong.
    """
    snap = _frame(_tight(100.0, 20.0), _tight(105.0, 30.0))
    iv, count = calc._extract_side_iv(snap, 100.0, 105.0, 'CE', 102.0, T_YEARS)

    k_lo, k_hi = math.log(100 / 102.0), math.log(105 / 102.0)
    expected = 20.0 + (0.0 - k_lo) / (k_hi - k_lo) * 10.0

    assert count == 2
    assert iv == pytest.approx(expected)
    assert iv != pytest.approx(25.0), "this is the unweighted mean, not an interpolation"


def test_at_the_geometric_midpoint_it_equals_the_mean(calc):
    """
    The one spot where averaging is correct — which is exactly why averaging
    everywhere else is a moving bias rather than a constant one.
    """
    spot = math.sqrt(100.0 * 105.0)
    snap = _frame(_tight(100.0, 20.0), _tight(105.0, 30.0))
    iv, _ = calc._extract_side_iv(snap, 100.0, 105.0, 'CE', spot, T_YEARS)
    assert iv == pytest.approx(25.0)


def test_the_bias_MOVES_with_spot(calc):
    """
    The damaging property. Holding the smile fixed and sliding spot across the
    bracket must change the answer monotonically; the mean would not move at all.
    """
    snap = _frame(_tight(100.0, 20.0), _tight(105.0, 30.0))
    readings = [calc._extract_side_iv(snap, 100.0, 105.0, 'CE', s, T_YEARS)[0]
                for s in (100.5, 102.0, 104.5)]

    assert readings == sorted(readings)
    assert readings[0] != pytest.approx(readings[-1])


def test_a_single_survivor_is_used_as_is(calc):
    """
    Nothing to interpolate between. Refusing would lose the observation on
    exactly the illiquid names where quotes fail, and `option_count` records
    which case applied so the two stay distinguishable in stored data.
    """
    snap = _frame(_tight(100.0, 20.0), _row(105.0, 30.0, bid=0.05, ask=30.0))
    iv, count = calc._extract_side_iv(snap, 100.0, 105.0, 'CE', 102.0, T_YEARS)

    assert count == 1
    assert iv == pytest.approx(20.0)


def test_no_usable_quote_means_no_reading(calc):
    snap = _frame(_row(100.0, 20.0, bid=0.05, ask=30.0),
                  _row(105.0, 30.0, bid=0.05, ask=30.0))
    assert calc._extract_side_iv(snap, 100.0, 105.0, 'CE', 102.0, T_YEARS) == (None, 0)


def test_only_the_requested_side_is_read(calc):
    snap = _frame(_tight(100.0, 20.0), _tight(105.0, 30.0),
                  _row(100.0, 99.0, bid=4.99, ask=5.01, side='PE'),
                  _row(105.0, 99.0, bid=4.99, ask=5.01, side='PE'))
    iv, count = calc._extract_side_iv(snap, 100.0, 105.0, 'CE', 102.0, T_YEARS)
    assert count == 2
    assert iv < 31.0, "PE rows are leaking into the CE reading"


# ============================================================================
# ⚠ No IV filter
# ============================================================================
def test_a_very_low_iv_is_ADMITTED(calc):
    """
    ⚠ MIN_IV_THRESHOLD = 5.0 would have dropped this. UNDERPRICED *is* an
    anomalously low IV, so the filter cut exactly the observations the signal
    exists to find — it did not narrow the distribution, it skewed it.
    """
    snap = _frame(_tight(100.0, 3.0), _tight(105.0, 3.5))
    iv, count = calc._extract_side_iv(snap, 100.0, 105.0, 'CE', 102.0, T_YEARS)

    assert count == 2
    assert 3.0 <= iv <= 3.5


def test_a_non_positive_iv_is_still_refused(calc):
    """`iv > 0` stays: a zero IV is not a low reading, it is an absent one."""
    snap = _frame(_tight(100.0, 0.0), _tight(105.0, 30.0))
    iv, count = calc._extract_side_iv(snap, 100.0, 105.0, 'CE', 102.0, T_YEARS)
    assert count == 1
    assert iv == pytest.approx(30.0)
