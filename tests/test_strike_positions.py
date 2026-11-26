"""
The shared strike-position convention, and the refactors that must not have
changed behaviour.

THE CONVENTION: signed integers, no zero.
    +1  the anchor — the first strike >= spot (so a spot landing exactly ON a
        strike makes that strike +1)
    -1  the strike directly below it
There is no 0, because spot lies BETWEEN two strikes.

Two of these tests are DIFFERENTIALS. They pin the pre-refactor bodies as
reference functions and assert the live code still agrees with them. That is the
point: the refactor consolidated five copies of "first strike >= spot" into one
function, and the only proof that consolidation was safe is that every caller
still returns exactly what it returned before.

THE ONE THAT MATTERS MOST — test_anchor_index_carries_no_policy. The three callers
deliberately DISAGREE about spot being above the whole ladder:

    atm_window_strikes     falls back to the LAST strike
    offset_map             returns {} — no wall gets a distance
    iv_calculator          drops that expiry — no IV signal

Folding that fallback into anchor_index would silence iv_calculator's guard, and
an asset whose price ran past every tracked strike would produce an IV reading
built from deep-ITM options at the top of the chain — fed through the CM step into
iv_signals.db and into the spread distribution every future z-score is measured
against, for 253 days, with no exception and no log line.

Pure: no database, no market data, no market hours. Safe to run at any time.

Run:  venv/bin/python -m pytest tests/test_strike_positions.py -q
"""

import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from market.strikes import anchor_index, atm_window_strikes, offset_map  # noqa: E402

UNIFORM = [100.0 + 5 * i for i in range(40)]
IRREGULAR = [100.0, 105.0, 110.0, 120.0, 140.0, 180.0, 260.0]
HALF_STEP = [50.0, 52.5, 55.0, 57.5, 60.0]
SMALL = [100.0, 105.0, 110.0, 115.0]

GRIDS = [[], [100.0], [100.0, 105.0], UNIFORM, IRREGULAR, HALF_STEP, SMALL]
SPOTS = [-5, 0, 49.0, 99.0, 99.999, 100.0, 100.001, 102.5, 105.0,
         107.0, 110.0, 137.5, 259.9, 260.0, 260.1, 9999.0]


# ---------------------------------------------------------------- convention

def test_anchor_is_plus_one_and_there_is_no_zero():
    m = offset_map(SMALL, 107.0)          # anchor is 110.0
    assert m[110.0] == 1
    assert m[105.0] == -1
    assert m[100.0] == -2
    assert m[115.0] == 2
    assert 0 not in m.values()


def test_spot_exactly_on_a_strike_makes_that_strike_the_anchor():
    """`>=` is load-bearing — the equality case is not an edge case to round away."""
    m = offset_map(SMALL, 110.0)
    assert m[110.0] == 1
    assert m[105.0] == -1


def test_offset_map_is_empty_above_the_grid_and_for_an_empty_grid():
    assert offset_map(SMALL, 9999.0) == {}
    assert offset_map([], 100.0) == {}


def test_no_offset_is_ever_zero_on_any_grid():
    for grid in GRIDS:
        for spot in SPOTS:
            assert 0 not in offset_map(grid, spot).values()


def test_irregular_spacing_does_not_disturb_counting():
    """Positions are counted, so uneven gaps are irrelevant."""
    m = offset_map(IRREGULAR, 115.0)      # anchor 120.0
    assert m[120.0] == 1
    assert m[110.0] == -1
    assert m[140.0] == 2                  # a 20-wide gap is still one position


# =================================================================
# DIFFERENTIALS — pinned pre-refactor bodies
# =================================================================

def _old_atm_window_strikes(strikes, spot, n_strikes):
    grid = sorted(set(strikes))
    if not grid:
        return []
    ai = None
    for i, s in enumerate(grid):
        if s >= spot:
            ai = i
            break
    if ai is None:
        ai = len(grid) - 1
    return grid[max(0, ai - n_strikes): min(len(grid), ai + n_strikes)]


def _old_get_bracket_strikes(snapshot, spot_price):
    strikes = sorted(snapshot['strike'].unique())
    if not strikes:
        return None, None
    above = [s for s in strikes if s >= spot_price]
    if not above:
        return None, None
    idx = strikes.index(above[0])
    if idx == 0:
        return None, None
    return strikes[idx - 1], strikes[idx]


def test_atm_window_strikes_is_unchanged():
    """
    Load-bearing twice over: it decides what the scorer can see AND what is
    archived to historical.db, the sole source of closing prices for every RV
    window. A change here desynchronises the OI window from the IV reading's
    bracket.
    """
    for grid in GRIDS:
        for spot in SPOTS:
            for n in (1, 2, 5, 20):
                assert (atm_window_strikes(grid, spot, n)
                        == _old_atm_window_strikes(grid, spot, n)), (grid[:3], spot, n)


def test_anchor_index_carries_no_policy():
    """
    THE IMPORTANT ONE. anchor_index must return None above the grid — NOT the
    last index — while atm_window_strikes must STILL fall back. If these two
    ever agree, the fallback has leaked into the shared rule and iv_calculator's
    guard is dead. See the module docstring.
    """
    grid = [100.0, 105.0, 110.0]
    assert anchor_index(grid, 5000.0) is None

    # the fallback still lives in atm_window_strikes, locally
    assert atm_window_strikes(grid, 5000.0, 2) == _old_atm_window_strikes(grid, 5000.0, 2)
    assert atm_window_strikes(UNIFORM, 9999.0, 3) == UNIFORM[-4:]

    # and no `idx == 0` guard either — that belongs to callers needing a pair
    assert anchor_index(grid, 99.0) == 0
    assert anchor_index(grid, 100.0) == 0


def test_iv_calculator_bracket_strikes_are_unchanged():
    """
    The highest-risk refactor: this pair feeds the CM interpolation, therefore every IV/RV
    signal, the IV Analysis card and the IV/RV ratio chart. A silent change here
    would show up only as slightly wrong volatility numbers.
    """
    from calc.iv_calculator import IVCalculator      # __init__ does no I/O
    calc = IVCalculator()
    for grid in GRIDS:
        snap = (pd.DataFrame({'strike': grid}) if grid
                else pd.DataFrame({'strike': pd.Series(dtype=float)}))
        for spot in SPOTS:
            assert (calc._get_bracket_strikes(snap, spot)
                    == _old_get_bracket_strikes(snap, spot)), (grid[:3], spot)
