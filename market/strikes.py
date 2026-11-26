"""
Strike positions — the single definition of "which position is this strike".

A wall's position is its distance from the price, counted in strikes — the
"(ATM+2)" beside each wall in the detail panel's Total OI card. The actual strike
at ATM+1 changes as spot moves; the position is what a reader compares.

Split out of `utils.py` on 2026-08-28, which held this, the time-block convention
and a display formatter under one name meaning "list". Nothing here changed.

# ============================================================================
# THE CONVENTION: signed integers, no zero.
# ============================================================================
#
#   +1  the ANCHOR — the first strike >= spot (so if spot lands exactly ON a
#       strike, that strike is +1)
#   -1  the strike directly below the anchor
#   +2  one above the anchor,  -2  two below,  and so on outward
#
# There is NO zero, because spot lies *between* two strikes. A label of 0 would
# name a position where no strike exists. This is why offsets are COUNTED on the
# ladder rather than derived by dividing a price difference by a nominal strike
# size: division invents strikes that were never listed, is not a bijection when
# spacing is irregular, and produces a 0 that nothing can consume.
"""

from typing import Dict, Iterable, List, Optional

import pandas as pd


# ---------------------------------------------------------------------------
# ⚠ anchor_index CARRIES NO POLICY. Do not add either guard to it.
# ---------------------------------------------------------------------------
# The callers disagree — deliberately — about what "no strike >= spot" means:
#
#   atm_window_strikes          falls back to the LAST strike (top n_strikes)
#   offset_map                  returns {} — no wall gets a distance
#   iv_calculator               warns, drops that expiry — no IV signal
#
# Two refuse; one falls back. Folding that fallback in here would silence
# iv_calculator's guard, so an asset whose price has run past every tracked
# strike would yield an IV reading built from deep-ITM options at the top of the
# chain — fed through the CM interpolation into iv_signals.db and into the spread
# distribution every future z-score is measured against, for 253 days, with no
# exception and no log line.
#
# Likewise the `idx == 0` check (no strike BELOW spot) lives only in
# iv_calculator, the caller that needs a PAIR. offset_map accepts index 0; the
# window clamps with max(0, ...).
# ---------------------------------------------------------------------------


def anchor_index(grid: List[float], spot: float) -> Optional[int]:
    """
    Index of the anchor — the first strike >= spot, i.e. position +1.

    `>=` is load-bearing: when spot lands exactly on a strike, THAT strike is
    the anchor.

    Args:
        grid: strikes ASCENDING and de-duplicated. Not normalised here, because
              the return value is an index into the caller's own list — sorting
              internally would return an index into a different list.
        spot: underlying price.

    Returns:
        The index, or None when spot is above every strike.

    Carries NEITHER the spot-above-grid fallback NOR the `idx == 0` check —
    see the warning above. Each caller owns its own answer.
    """
    for i, strike in enumerate(grid):
        if strike >= spot:
            return i
    return None


def offset_map(strikes: Iterable[float], spot: float) -> Dict[float, int]:
    """
    `{strike: signed offset}` for EVERY strike on the ladder — not just ATM±5.

    The scorer looks each wall's strike up in it to store the wall's distance
    from the price. Walls sitting far out (ATM+9, say) get their true position
    rather than a fabricated one.

    Normalises internally, so an unsorted or duplicated input cannot corrupt the
    result — safe because the return is keyed by strike VALUE, not by index.

    Returns `{}` when spot is above every strike, or when the grid is empty.
    """
    grid = sorted(set(strikes))
    if not grid:
        return {}
    idx = anchor_index(grid, spot)
    if idx is None:
        return {}
    return {
        strike: (i - idx if i < idx else i - idx + 1)
        for i, strike in enumerate(grid)
    }


# ============================================================================
# ATM WINDOW — the single definition of "the strikes nearest spot"
# ============================================================================
#
# THIS ARITHMETIC IS LOAD-BEARING IN TWO PLACES THAT MUST AGREE:
#
#   market.oi_marking.filter_strikes_for_oi_processing
#       decides WHAT THE SCORER CAN SEE. A strike outside this window can never
#       be marked as an OI wall, so it can never open a thesis, so it can never
#       produce an alert.
#
#   eod/historical_extractor.HistoricalExtractor._filter_atm_strikes
#       decides WHAT IS ARCHIVED to historical.db, which is the sole source of
#       closing prices for every RV window — and therefore for every IV/RV
#       signal, the IV Analysis card, and the IV/RV ratio chart.
#
# If those two ever disagree, the scorer and the volatility history are built
# from different strike sets, silently, with no error anywhere. They previously
# held two independent copies of the code below (plus a third, unused, here).
# Keep it one copy.
#
# The callers deliberately keep their own guards, logging, .copy() and grouping —
# only the arithmetic lives here, because the arithmetic is the part that must
# not drift.


def atm_window_strikes(strikes, spot: float, n_strikes: int) -> list:
    """
    The `ATM±n_strikes` window of a strike grid — `2 * n_strikes` strikes.

    Anchored at the UPPER BRACKET: the first strike >= spot. The window is the
    anchor's `n_strikes` predecessors and `n_strikes - 1` successors, i.e. the
    bracket pair (one strike just below spot, one at or above it) plus
    `n_strikes - 1` further out on each side. There is no zero-offset "ATM"
    strike — ATM is a position *between* two strikes, not a strike.

    Anchoring on the upper bracket rather than the nearest strike is deliberate
    and must not be changed casually: `iv_calculator._get_bracket_strikes`
    anchors the same way, so a change here would desynchronise the OI window from
    the IV reading's bracket.

    Falls back to the highest strike when spot is above the entire grid, which
    yields the top `n_strikes` — the same degenerate case both callers already
    handled identically.

    Args:
        strikes:   any collection of strike prices. Normalised internally to a
                   sorted, de-duplicated list, so callers cannot corrupt the
                   window by passing an unsorted or duplicated grid.
        spot:      underlying price. Callers are responsible for rejecting
                   non-positive spot BEFORE calling (both currently return the
                   unfiltered frame in that case, with their own logging).
        n_strikes: half-width. 20 → 40 strikes.

    Returns:
        list of selected strikes, ascending. Empty if `strikes` is empty.
    """
    grid = sorted(set(strikes))
    if not grid:
        return []

    idx = anchor_index(grid, spot)
    if idx is None:
        # Spot is above the whole grid, so the last strike is the closest thing
        # to an anchor. THIS FALLBACK IS LOCAL BY DESIGN — the other anchor
        # callers refuse instead of falling back. Moving it into
        # anchor_index would silence iv_calculator's guard and let an IV signal
        # be built from the top of the ladder. See the warning above
        # anchor_index.
        idx = len(grid) - 1

    start_index = max(0, idx - n_strikes)
    end_index = min(len(grid), idx + n_strikes)
    return grid[start_index:end_index]


def filter_atm_strikes(df: pd.DataFrame, spot: float, n_strikes: int) -> pd.DataFrame:
    """
    DataFrame convenience over `atm_window_strikes` — filter `df` to the window.

    Returns `df` UNCHANGED when it is empty, when `spot` is missing or
    non-positive, or when it has no strikes. That matches what both live callers
    do in those cases: keep everything rather than silently emit a wrong window.

    Does not copy and does not group. A caller that needs an independent frame
    should `.copy()`; a caller with several assets or dates must group first and
    call this per group, because one window is only meaningful for one spot.
    """
    if df.empty:
        return df
    if spot is None or spot <= 0:
        return df

    selected = atm_window_strikes(df['strike'].unique(), spot, n_strikes)
    if not selected:
        return df

    return df[df['strike'].isin(selected)]


def format_strike(value, *, grouped: bool = False) -> str:
    """
    A strike as display text, never rounded onto a neighbouring strike.

    A whole strike has no decimals (`22500`); a half strike keeps its half
    (`402.5`). Ten of the tracked stocks list strikes 2.50 apart, so half of
    their strikes end in .50 — and the whole-number format `{strike:.0f}` used
    to print those as strikes that do not exist: Python rounds an exact half to
    the even neighbour, so 402.50 read `402` and 407.50 read `408`. A gamma
    level that falls between strikes (zero gamma) keeps up to two decimals.
    `grouped` adds thousands separators (`22,500`) for the surfaces that show
    them.

    The one strike formatter for every surface that shows a strike: the
    alerter's Telegram message and log line, the detail panel and the drawers.
    It lives here, beside the rest of the strike convention, rather than in
    `dashboard/format.py`, because the alerter needs it and no service imports
    dashboard code.
    """
    text = f"{float(value):,.2f}" if grouped else f"{float(value):.2f}"
    return text.rstrip("0").rstrip(".")
