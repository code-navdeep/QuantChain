"""
IV vs Realized Volatility Calculator

Detects options mispricing via cross-snapshot statistical IV/RV comparison.
Uses historical.db for realized volatility (RV windows: 252/180/90/25 trading days).
Uses bracket-2 ATM strikes (one above, one below spot) with per-side analysis.
CM-25 interpolation: VIX-style variance weighting between the two bracketing
expiries (T1 <= 25 < T2 trading days) to normalize to a fixed 25-day tenor.
The spread is log(IV / RV_25), formed once a day from one daily observation (the
latest row stamped at or after 15:00). Today's spread is z-scored against the
median and 1.4826 x MAD of the past spreads at every lookback tier (252 / 180 /
90 / 22 days), and all four z values are stored. The location absorbs the
structural variance risk premium, so z = 0 is the normal regime.

The reading is classified at DISPLAY time, from the z at the chosen tier, by
iv_rules.classify (per side — call and put independently); nothing is stored:
- z > 2  -> OVERPRICED (moderate)      z > 3  -> OVERPRICED (high)
- z < -2 -> UNDERPRICED (moderate)     z < -3 -> UNDERPRICED (high)

Read: options_database.db via OptionsReader (read-only)
Read: historical.db (daily closing prices, read-only)
Read+Write: iv_signals.db (persistent IV signal history, 253 trading day retention)
Triggered by: oi_daemon.py via ZMQ snapshot_ready events
"""

import sqlite3
import math
import pandas as pd
import numpy as np
import logging
import os
from datetime import datetime, date
from typing import Dict, Optional, Tuple
from contextlib import contextmanager

from store import db
from market import iv_rules
from analytics import temporal
from analytics import zscore as analytics_zscore
from calc.cycle_buffer import CycleBuffer
from store.options_reader import OptionsReader
from market.strikes import anchor_index
from market.timeblocks import sql_minute_of_day
# Directly from the owner. utils.py re-exported this, giving it two import
# paths; that shim died with the split.
from market.market_calendar import load_holidays

logger = logging.getLogger(__name__)

# The loader lives in market.market_calendar — it was byte-identical here and in oi.py.
_HOLIDAYS: frozenset = load_holidays()
_HOLIDAYS_NP = (np.array(sorted(_HOLIDAYS), dtype='datetime64[D]')
                if _HOLIDAYS else np.array([], dtype='datetime64[D]'))

# `count_trading_days` moved to analytics.temporal on 2026-11-14 — it read the
# module-level holiday set here, and the scorer needed the same counter for
# days_to_expiry and days_since_shift. One definition; the holidays go in as an
# argument.


# ============================================================================
# THE DAILY OBSERVATION — one snapshot per day feeds every lookback
# ============================================================================
#
# The latest row of the day stamped at or after 15:00:00. Since 2026-11-16 that
# is the POST-CLOSE row: the engine fetches every asset's three expiries once a
# day, after the window closes at 15:30 (~15:30 to ~15:52), and that cycle is the
# only one the IV layer receives — intraday sweeps carry the front expiry alone,
# which cannot form the CM bracket. The window still opens at 15:00 so that, on a
# day the post-close cycle fails for an asset, a full cycle that happened to land
# in blocks 24-25 would count.
#
# ⚠ NOT MAX(timestamp). That is whatever the collection happened to produce
# last — usually the post-close row, but 14:50 or 11:50 on a day collection
# stopped early. IV has a pronounced intraday profile, so an observation time
# that wanders by hours injects noise into the daily series the whole cascade is
# measured against.
#
# ⚠ TIME-BASED, NOT BLOCK-BASED, deliberately. This was "blocks 24-25" until
# 2026-11-16 (two blocks, not one, because the ~18-minute revisit of that era
# let an asset skip block 25 entirely — 71 of 86 covered by block 25 alone,
# measured). A block-based window cannot admit a post-close row: there is no
# block 26, by design, and sql_time_block is undefined past 15:29:59. A minute
# floor needs neither the session gate nor the block formula.
#
# A day with no row from 15:00 is SKIPPED. No fallback, no substitution — the
# same convention market.timeblocks.time_block follows in returning None rather
# than clipping.
OBSERVATION_FROM_MINUTE = 15 * 60     # 15:00:00


# The tenor and the RV windows live in iv_rules, because the DISPLAY needs them
# too and cannot import this module — iv_calculator calls load_holidays() at
# import, and dashboard import must stay free of file I/O. Re-exported here so
# every reference inside this file reads as a local name.
CM_TENOR_DAYS = iv_rules.CM_TENOR_DAYS
RV_WINDOWS = list(iv_rules.RV_WINDOWS)
SPREAD_RV_WINDOW = iv_rules.SPREAD_RV_WINDOW
SPREAD_RV_COLUMN = iv_rules.SPREAD_RV_COLUMN
rv_columns = iv_rules.rv_columns


# ⚠ ONE RV WINDOW FEEDS THE SPREAD, FIXED AT THE CM TENOR — see iv_rules.
#
# There used to be a TIER_RV_MAP pairing each lookback tier with its own RV
# column, so the 252 tier measured a 25-trading-day IMPLIED vol against a
# 252-trading-day REALIZED one. That is not a longer view of the same quantity —
# it is a different quantity. After a shock rv_252 stays elevated for a year
# while the short window normalises in weeks, so two tiers could carry OPPOSITE
# SIGNS at the same moment while presenting as one signal at four horizons. The
# coupling existed for data availability, not for economics.
#
# With one window the tiers become pure DEPTHS OF HISTORY over a single,
# consistently-defined series — the shape analytics.zscore implements everywhere
# else. Matching the window to the tenor also equalises estimator noise: RV over
# N days has sampling error about sigma/sqrt(2N), so comparing a 25-day implied
# against a 252-day realized compares a noisy quantity to a smooth one.


# ============================================================================
# QUOTE QUALITY — the rule lives in iv_rules
# ============================================================================
#
# It moved there 2026-08-27. This module calls load_holidays() at import, so
# anything importing a rule FROM here inherits file I/O at import time. That is
# the same reason CM_TENOR_DAYS lives in iv_rules.
#
# Re-exported rather than referenced through iv_rules everywhere, matching the
# RV_WINDOWS aliases above. These are the SAME objects, so they cannot drift.
MAX_QUOTE_VOL_POINTS = iv_rules.MAX_QUOTE_VOL_POINTS
quote_uncertainty_vol_points = iv_rules.quote_uncertainty_vol_points


def vvol_columns() -> tuple:
    """
    The VoVol columns, generated — `call_vvol_252` … `put_vvol_22`.

    ⚠ THE SUFFIXES ARE LOOKBACK TIERS, NOT RV WINDOWS. They stay 252/180/90/22
    while `rv_22` becomes `rv_25`, because VoVol counts DAYS OF HISTORY over the
    IV series and has no RV in it at all. Renaming them alongside the RV columns
    would repeat, in the other direction, the collision that had `22` meaning
    three separate things in this file.
    """
    return tuple(f'{side}_vvol_{tier}'
                 for side in ('call', 'put')
                 for tier in analytics_zscore.LOOKBACK_TIERS)


def z_columns() -> tuple:
    """
    Every per-tier spread-z column, generated — `call_z_252` … `put_z_22`.

    Never hand-written. At eight names a typo is a column that exists, is
    computed on every snapshot, and is never written — the same silent trap
    `ALLOWED_SCORE_COLUMNS` sets for `component_scores`.

    The tier list comes from analytics.zscore, so this cannot drift from the
    cascade that fills the columns.
    """
    return tuple(f'{side}_z_{tier}'
                 for side in ('call', 'put')
                 for tier in analytics_zscore.LOOKBACK_TIERS)


def _eod_window_sql(ts_col: str = 'timestamp') -> str:
    """
    WHERE predicate admitting rows eligible to be a day's observation: stamped
    at or after OBSERVATION_FROM_MINUTE (15:00), no ceiling — see the block
    above for why the post-close row must pass.
    """
    return f"{sql_minute_of_day(ts_col)} >= {OBSERVATION_FROM_MINUTE}"


class IVCalculator:
    """
    Implied Volatility vs Realized Volatility Calculator

    Reads from: options_database.db (via OptionsReader)
    Reads from: historical.db (daily closing prices)
    Writes to: iv_signals.db (persistent IV signal history)
    """

    # RV_WINDOWS is module-level, so the column generators can read it.
    #
    # There is NO MIN_IV_THRESHOLD. Its stated job was "removes data errors and
    # far-OTM noise", and half of that is inapplicable by construction: only the
    # two strikes bracketing spot are ever read, the most liquid contracts on the
    # chain, so there is no far-OTM here. What it actually did was truncate the
    # LEFT TAIL of the distribution being z-scored — and UNDERPRICED *is* an
    # anomalously low IV, so it cut exactly the observations the signal exists to
    # find. It did not narrow the distribution, it skewed it. Against RV = 20 a
    # 5% floor made any vol crush below a quarter of RV invisible.
    #
    # Quote quality is judged instead by the vol-point gate, and a bad broker IV
    # is now absorbed by the robust scale rather than excluded by a threshold
    # that cannot tell garbage from signal.
    #
    # There is no price floor here either. Until 2026-11-16 iv_rules.quote_is_usable
    # fell back to `last_price >= 1.00` when a quote was one-sided; that branch is
    # gone — a contract without a two-sided quote contributes no IV, because after
    # the close its last trade is hours old.

    # The spread z-score thresholds are NOT here — they live in iv_rules, with
    # the spread definition itself. IV/RV fires no alerts, so OVERPRICED /
    # UNDERPRICED is a rendering computed at display time, and five dashboard
    # sites need the same rule.

    # ⚠ THE LOOKBACK TIERS COME FROM analytics.zscore, NOT FROM HERE.
    # A local copy would fork this reading from the dashboard, which generates its
    # column names and Lookback pills from the shared tuple. There is also no
    # MIN_HISTORY_DAYS: with `count >= tier`, the 22-day floor IS
    # min(LOOKBACK_TIERS), so there is nothing to keep in sync.
    LOOKBACK_TIERS = analytics_zscore.LOOKBACK_TIERS

    # SPREAD_RV_WINDOW / SPREAD_RV_COLUMN are module-level, beside RV_WINDOWS.

    def __init__(self,
                 source_db: str = "data/options_database.db",
                 iv_signals_db: str = "data/iv_signals.db",
                 historical_db: str = "data/historical.db"):
        self.source_db = source_db
        self.iv_signals_db = iv_signals_db
        self.historical_db = historical_db
        self._initialized = False
        # The flush rule is shared with GEXCalculator — see cycle_buffer.py.
        self._buffer = CycleBuffer('IV')

    def _ensure_initialized(self):
        """Lazy initialization — creates DB connections on first use."""
        if not self._initialized:
            if not os.path.exists(self.source_db):
                raise FileNotFoundError(f"Source database not found: {self.source_db}")

            self.reader = OptionsReader(source_db=self.source_db)
            self._init_iv_signals_database()

            self._initialized = True

            logger.info(f"IVCalculator initialized")
            logger.info(f"Source DB: {self.source_db}")
            logger.info(f"IV Signals DB: {self.iv_signals_db}")
            logger.info(f"Historical DB: {self.historical_db}")

    @contextmanager
    def _get_signals_connection(self):
        """Read-write connection to iv_signals.db. db.py owns the settings."""
        with db.read_write(self.iv_signals_db) as conn:
            yield conn

    @contextmanager
    def _get_historical_connection(self):
        """Read-only connection to historical.db. db.py owns the settings."""
        with db.read_only(self.historical_db) as conn:
            yield conn

    def _init_iv_signals_database(self):
        """
        Create iv_signals table if not exists.

        ⚠ The per-tier z columns are GENERATED from z_columns(); do not spell
        them out. And CREATE TABLE IF NOT EXISTS does NOT alter an existing
        table — the project keeps no migrations, so a schema change means
        deleting the database and letting it recreate.
        """
        os.makedirs(os.path.dirname(self.iv_signals_db) or '.', exist_ok=True)

        def _decl(names):
            return ',\n                    '.join(f'{c} REAL' for c in names)

        rv_cols = _decl(rv_columns())
        z_cols = _decl(z_columns())
        vvol_cols = _decl(vvol_columns())

        with self._get_signals_connection() as conn:
            conn.executescript(f'''
                CREATE TABLE IF NOT EXISTS iv_signals (
                    underlying_symbol TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    expiry TEXT,
                    spot_price REAL,

                    {rv_cols},

                    call_iv REAL,
                    put_iv REAL,
                    call_option_count INTEGER,
                    put_option_count INTEGER,

                    {z_cols},

                    {vvol_cols},

                    PRIMARY KEY (underlying_symbol, timestamp)
                );

                CREATE INDEX IF NOT EXISTS idx_iv_symbol_time
                ON iv_signals(underlying_symbol, timestamp DESC);
            ''')
            conn.commit()

    # ------------------------------------------------------------------
    # Strike selection
    # ------------------------------------------------------------------

    def _get_bracket_strikes(self, snapshot: pd.DataFrame,
                             spot_price: float) -> Tuple[Optional[float], Optional[float]]:
        """
        Find the two strikes immediately bracketing spot (one below, one above).
        Returns (strike_below, strike_above) or (None, None) if spot is outside grid.

        These are positions -1 and +1 under the shared offset convention in
        utils: `strike_above` is the anchor (first strike >= spot, so a spot
        landing exactly ON a strike makes that strike the anchor), and
        `strike_below` is the one directly beneath it.

        Both guards below are THIS CALLER'S policy and stay here. market.strikes.anchor_index
        carries neither — atm_window_strikes deliberately falls back to the last
        strike where this function refuses, and folding that fallback into the
        shared rule would silence the first guard and produce an IV reading built
        from deep-ITM options at the top of the chain.
        """
        strikes = sorted(snapshot['strike'].unique())
        if not strikes:
            return None, None

        bracket_idx = anchor_index(strikes, spot_price)
        if bracket_idx is None:
            logger.warning(
                f"Spot {spot_price} above all tracked strikes "
                f"(max={strikes[-1]}). No IV signal."
            )
            return None, None

        if bracket_idx == 0:
            logger.warning(
                f"Spot {spot_price} below all tracked strikes "
                f"(min={strikes[0]}). No IV signal."
            )
            return None, None

        return strikes[bracket_idx - 1], strikes[bracket_idx]

    def _quote_is_usable(self, row, spot_price: float,
                         t_years: float) -> bool:
        """
        Is this contract's quote meaningful enough to take an IV from?

        One path since 2026-11-16: both quotes present and the vol-point gate
        satisfied. A one-sided or absent quote is refused — the last_price
        fallback that used to catch it admitted stale post-close prices (the
        measurement is recorded beside MAX_QUOTE_VOL_POINTS in iv_rules).

        ⚠ NO IV FILTER. MIN_IV_THRESHOLD is gone — see the class body. Quote
        quality is judged from the QUOTE, not from the value being measured.

        ⚠ THE RULE ITSELF IS iv_rules.quote_is_usable. All that lives here is the
        adaptation of a DataFrame row to it — and that is not incidental:
        `row.get` returns None for a column the QUERY did not select, which is
        exactly how the vega branch stayed unreachable on the live path until
        options_reader began selecting bid_price and ask_price. A missing column
        and a missing quote are indistinguishable here, and both are now REFUSED,
        so a dropped SELECT column refuses every contract rather than admitting
        them all on the floor.
        """
        return iv_rules.quote_is_usable(
            row.get('bid_price'), row.get('ask_price'), spot_price, t_years)

    def _extract_side_iv(self, snapshot: pd.DataFrame,
                         strike_below: float, strike_above: float,
                         side: str, spot_price: float,
                         t_years: float) -> Tuple[Optional[float], int]:
        """
        IV for one side, interpolated to k = ln(K/S) = 0.

        Returns (iv_at_the_money, option_count) where count is 0, 1 or 2.

        ⚠ INTERPOLATED, NOT AVERAGED. The previous form took the unweighted mean
        of the two bracket strikes, which is only correct when spot sits exactly
        halfway between them. Under skew the error is about
        (dsigma/dk) * (k_spot - k_midpoint) — and the damaging part is that it
        MOVES: as spot drifts through the ladder the bias oscillates, is not
        mean-zero conditional on anything, and lands in the DENOMINATOR of the
        z-score. Worst on wide-spaced strikes, which is most of the roster.

        ⚠ LOG-MONEYNESS, AND ON IV RATHER THAN PRICE. The smile is approximately
        linear in k near the money, so interpolating IV there is nearly
        unbiased. Interpolating the option PRICE would not be: price is convex in
        K, so a straight line sits above the true curve.

        ⚠ A SINGLE SURVIVOR IS USED AS-IS. With one strike there is nothing to
        interpolate between, and refusing would lose the observation entirely —
        worst on exactly the illiquid names where quotes fail. The positional
        bias returns for that one reading only, and `option_count` already
        records which case applied (1 or 2), so the two remain distinguishable
        in stored data and can be filtered later.
        """
        bracket = snapshot[
            (snapshot['strike'].isin([strike_below, strike_above])) &
            (snapshot['option_type'] == side) &
            (snapshot['iv'] > 0)
        ]
        if bracket.empty or spot_price <= 0:
            return None, 0

        usable = [r for _, r in bracket.iterrows()
                  if self._quote_is_usable(r, spot_price, t_years)]
        if not usable:
            return None, 0

        if len(usable) == 1:
            return float(usable[0]['iv']), 1

        # Two strikes: interpolate linearly in k to k = 0. `below` has k < 0 and
        # `above` has k >= 0 by construction of the bracket, so the weight is a
        # true interpolation and never an extrapolation.
        points = sorted(((math.log(float(r['strike']) / spot_price), float(r['iv']))
                         for r in usable), key=lambda p: p[0])
        (k_lo, iv_lo), (k_hi, iv_hi) = points[0], points[-1]

        if k_hi == k_lo:
            return float((iv_lo + iv_hi) / 2.0), len(usable)

        w = (0.0 - k_lo) / (k_hi - k_lo)
        return float(iv_lo + w * (iv_hi - iv_lo)), len(usable)

    # ------------------------------------------------------------------
    # Cross-snapshot sigma (daily-resolution)
    # ------------------------------------------------------------------

    def _compute_spread_stats(self, underlying_symbol: str, side: str,
                              lookback_days: int,
                              rv_col: str,
                              as_of_date: str = None,
                              conn=None) -> Tuple[Optional[float], Optional[float], int]:
        """
        ROBUST location and scale of the daily spread over `lookback_days`.

        Returns (scale, location, sample_count) — median and 1.4826 * MAD, not
        mean and standard deviation. The positions match the previous
        (std, mean, count) so callers are unchanged, but the quantities are not
        the same and the name says so: a function called `_compute_..._std`
        returning a MAD is exactly the kind of lying name this file has already
        been bitten by.

        Returns (None, None, 0) when there is not enough history.

        The spread itself is computed HERE, in Python, over the two raw columns —
        see iv_rules for why there is no SQL form of it.
        """
        col = 'call_iv' if side == 'CE' else 'put_iv'

        # Only the GUARD comes from iv_rules now: it belongs in the WHERE because
        # it decides which rows are fetched, and it must admit exactly the rows
        # iv_rules.spread() can score.
        spread_guard = iv_rules.spread_guard_sql(col, rv_col)
        # MAX(timestamp) below means "latest FROM 15:00 onward", because the
        # WHERE has already applied the observation floor — so it is the
        # post-close row on a normal day. A day with nothing from 15:00 forms no
        # group and is skipped.
        eod_window = _eod_window_sql()

        def _run(c):
            if as_of_date:
                query = f"""
                    SELECT {col} AS iv, {rv_col} AS rv FROM iv_signals
                    WHERE underlying_symbol = ?
                      AND {spread_guard}
                      AND {eod_window}
                      AND date(timestamp) < ?
                    GROUP BY date(timestamp)
                    HAVING timestamp = MAX(timestamp)
                    ORDER BY date(timestamp) DESC
                    LIMIT ?
                """
                params = [underlying_symbol, as_of_date, lookback_days]
            else:
                query = f"""
                    SELECT {col} AS iv, {rv_col} AS rv FROM iv_signals
                    WHERE underlying_symbol = ?
                      AND {spread_guard}
                      AND {eod_window}
                    GROUP BY date(timestamp)
                    HAVING timestamp = MAX(timestamp)
                    ORDER BY date(timestamp) DESC
                    LIMIT ?
                """
                params = [underlying_symbol, lookback_days]
            return pd.read_sql_query(query, c, params=params)

        if conn is not None:
            df = _run(conn)
        else:
            with self._get_signals_connection() as c:
                df = _run(c)

        # No minimum-history guard here, deliberately. The LIMIT is
        # `lookback_days`, so len(df) <= tier, and the caller admits a tier only
        # on `count >= tier` — which already requires exactly `tier`
        # observations. A MIN_HISTORY_DAYS check would be a second copy of the
        # floor, which analytics/zscore.py records deleting for this exact
        # reason: "with >= tier, the 22-day floor IS min(LOOKBACK_TIERS), so
        # there is nothing to keep in sync".
        #
        # One definition of the spread, applied to the history exactly as it is
        # applied to the current value. The SQL guard already excluded every row
        # spread() would refuse, so nothing here should come back None — but a
        # None becomes a hole rather than a zero, which is the correct failure if
        # that ever stops being true.
        spreads = [s for s in (iv_rules.spread(iv, rv)
                               for iv, rv in zip(df['iv'], df['rv']))
                   if s is not None]

        location, scale = analytics_zscore.robust_location_scale(spreads)
        return scale, location, len(spreads)

    @staticmethod
    def _empty_spread_cascade() -> Dict:
        """
        The cascade's shape with nothing filled in.

        ⚠ ONE definition of these keys. `_run_cm_pipeline` needs the same
        shape for a side with no IV, and it used to carry its own hand-written
        copy — so a key added to one and not the other would read as None, which
        is indistinguishable from "this tier had no data".
        """
        empty = {}
        for tier in IVCalculator.LOOKBACK_TIERS:
            empty[f'scale_{tier}'] = None
            empty[f'loc_{tier}'] = None
        return empty

    def _compute_spread_cascade(self, underlying_symbol: str, side: str,
                                as_of_date: str = None, conn=None) -> Dict:
        """
        Robust location and scale of the spread at every lookback tier.

        Returns dict with keys:
            scale_252/180/90/22: per-tier 1.4826 * MAD (None if insufficient data)
            loc_252/180/90/22:   per-tier median       (None if insufficient data)

        ⚠ NO WINNER IS PICKED. There is no active_scale, active_loc, tier_used
        or active_rv_window any more. This was the LAST place in the system that
        collapsed four tiers into one — VoVol already stored four and let the
        reader choose. IV/RV
        fires no alerts anywhere, so nothing needed a tier chosen at write time;
        the choice belongs to whoever is looking at it.

        The keys say `scale` and `loc`, not `std` and `mean`, because that is
        what they now hold. Naming a MAD `std` is the same trap as the literal
        `22` meaning three different things in this file.
        """
        result = self._empty_spread_cascade()

        for tier in self.LOOKBACK_TIERS:
            # ONE RV column for every tier. The tier is a DEPTH OF HISTORY over a
            # single series, not a different series — see SPREAD_RV_COLUMN.
            scale, location, count = self._compute_spread_stats(
                underlying_symbol, side, tier, SPREAD_RV_COLUMN, as_of_date, conn
            )
            if count >= tier:
                result[f'scale_{tier}'] = scale
                result[f'loc_{tier}'] = location

        return result

    def _z_by_tier(self, iv: Optional[float], rv_by_window: Dict,
                   cascade: Dict) -> Dict[int, Optional[float]]:
        """
        The current spread z-scored at EVERY tier, `{tier: z|None}`.

        ⚠ EVERY TIER USES THE SAME RV — the tenor-matched one. The current value
        is ONE number; the tiers differ only in how much history it is judged
        against. An earlier design gave each tier its own RV column, which made
        the 252 tier a different quantity rather than a longer view of the same
        one; see SPREAD_RV_COLUMN for why that was wrong.

        None wherever a tier cannot produce a reading: no IV, no RV, too little
        history, or a flat window. Never inf or nan — see
        analytics.zscore.z_from_stats.
        """
        current = iv_rules.spread(iv, rv_by_window.get(SPREAD_RV_WINDOW))
        return {tier: analytics_zscore.z_from_stats(current,
                                                    cascade[f'loc_{tier}'],
                                                    cascade[f'scale_{tier}'])
                for tier in self.LOOKBACK_TIERS}

    # ------------------------------------------------------------------
    # Volatility of Volatility (VoVol)
    # ------------------------------------------------------------------

    def _compute_vvol(self, underlying_symbol: str, side: str,
                      lookback_days: int,
                      as_of_date: str = None,
                      conn=None) -> Tuple[Optional[float], int]:
        """
        VoVol = std(Δ log IV) over `lookback_days` trading days — the
        PROPORTIONAL daily jumpiness of implied vol.

        Returns (vvol, sample_count) where sample_count is the number of daily
        changes.

        ⚠ LOG DIFFERENCES, NOT RAW ONES. std(ΔIV) is in absolute vol points and
        therefore scales with the vol level: a 60-vol asset shows larger absolute
        moves than a 12-vol one at identical proportional jumpiness. That is the
        same defect the log-ratio spread fixes — except VoVol is never z-scored,
        so nothing absorbs it. It is stored raw and rendered raw, and "low VoVol"
        in the two-axis regime read had no scale at all until this changed.

        A value of 0.05 now reads as "IV typically moves 5% of its own level per
        day", which means the same thing on every asset.

        ⚠ DO NOT make this robust. analytics.zscore.robust_location_scale exists
        because an outlier in the SPREAD is contamination. Here a large jump is
        the quantity being measured — signal and outlier are the same
        observation, and only intent separates them, so a robust scale would
        systematically suppress exactly what VoVol reports.
        """
        col = 'call_iv' if side == 'CE' else 'put_iv'
        # Same daily observation as the spread cascade. If only one of the two
        # moved, the spread history and the VoVol history would sample different
        # days out of one table, with nothing raised.
        eod_window = _eod_window_sql()

        def _run(c):
            if as_of_date:
                query = f"""
                    SELECT {col} AS iv FROM iv_signals
                    WHERE underlying_symbol = ?
                      AND {col} IS NOT NULL
                      AND {eod_window}
                      AND date(timestamp) < ?
                    GROUP BY date(timestamp)
                    HAVING timestamp = MAX(timestamp)
                    ORDER BY date(timestamp) DESC
                    LIMIT ?
                """
                params = [underlying_symbol, as_of_date, lookback_days + 1]
            else:
                query = f"""
                    SELECT {col} AS iv FROM iv_signals
                    WHERE underlying_symbol = ?
                      AND {col} IS NOT NULL
                      AND {eod_window}
                    GROUP BY date(timestamp)
                    HAVING timestamp = MAX(timestamp)
                    ORDER BY date(timestamp) DESC
                    LIMIT ?
                """
                params = [underlying_symbol, lookback_days + 1]
            return pd.read_sql_query(query, c, params=params)

        if conn is not None:
            df = _run(conn)
        else:
            with self._get_signals_connection() as c:
                df = _run(c)

        # Only an arithmetic guard, not a history floor: np.diff on fewer than
        # two rows gives an empty array and np.std would return NaN with a
        # warning. The real floor is the cascade's `count >= tier`.
        if len(df) < 2:
            return None, 0

        iv_series = df['iv'].values[::-1]       # ascending chronological

        # The query already requires the column IS NOT NULL, and _cm returns None
        # rather than a non-positive IV, so every value here is > 0. Refuse
        # rather than let a log domain error through if that ever stops holding.
        if not np.all(iv_series > 0):
            return None, 0

        iv_changes = np.diff(np.log(iv_series))   # len = len(iv_series) - 1
        return float(np.std(iv_changes, ddof=1)), len(iv_changes)

    def _compute_vvol_cascade(self, underlying_symbol: str, side: str,
                               as_of_date: str = None,
                               conn=None) -> Dict[int, Optional[float]]:
        """
        Compute VoVol at all four LOOKBACK_TIERS independently: 252d, 180d, 90d, 22d.
        Each tier is computed whether or not a longer tier is available — all four are stored.

        Returns {252: v, 180: v, 90: v, 22: v} where each value is None if insufficient data.
        """
        result: Dict[int, Optional[float]] = {t: None for t in self.LOOKBACK_TIERS}
        for tier in self.LOOKBACK_TIERS:
            vvol, count = self._compute_vvol(underlying_symbol, side, tier, as_of_date, conn)
            if count >= tier:
                result[tier] = vvol
        return result

    # ------------------------------------------------------------------
    # There is NO _classify_alert here any more.
    #
    # This calculator stores the z at every tier and nothing else. OVERPRICED /
    # UNDERPRICED and high / moderate are a RENDERING of those numbers against
    # thresholds, and they are produced at display time by iv_rules.classify —
    # the one rule, shared with the five dashboard sites that need it.
    #
    # A wrapper here would be a second entry point into that classification with
    # no consumer, free to drift from the one the screen actually uses.
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Realized volatility
    # ------------------------------------------------------------------

    def _calculate_realized_volatility(self, underlying_symbol: str,
                                       as_of_date: str = None,
                                       conn=None) -> Dict[int, Optional[float]]:
        """
        Calculate annualized realized volatility for all available windows in one pass.

        Tries RV_WINDOWS [252, 180, 90, 25] against the same price fetch.
        Returns {window: rv_value_or_None} for each window.
        Returns all-None dict if fewer than 26 prices exist (25d minimum needs 26 prices).

        Args:
            underlying_symbol: e.g., 'asset_13_IDX_I'
            as_of_date: Optional date ceiling for backfill (prevents using future prices).
            conn: Optional pre-opened historical.db connection.
        """
        rv_by_window: Dict[int, Optional[float]] = {w: None for w in RV_WINDOWS}

        if not os.path.exists(self.historical_db):
            logger.warning(f"Historical database not found: {self.historical_db}")
            return rv_by_window

        max_window = RV_WINDOWS[0]  # 252

        # ⚠ `MIN(expiry)` SELECTS WHICH ROW THE PRICE COMES FROM. Its value is
        # never used — it is there purely to pin `underlying_price`.
        #
        # A (symbol, date) group holds ONE ROW PER EXPIRY. The engine sweeps an
        # asset's expiries a few seconds apart, so spot genuinely differs between
        # them: measured 3250.0 against 3267.3 on asset_2031 for 2026-08-31, a
        # 0.53% spread across 13 seconds.
        #
        # A bare column under GROUP BY takes an UNSPECIFIED row in SQLite, and
        # "unspecified" is not academic here — measured 2026-08-31, the identical
        # query returned the FRONT month's price against the real archive and the
        # FAR month's against the test fixture in tests/test_rv_computation.py.
        # Same SQL, opposite choices, decided by table contents and query plan.
        # So the daily close was whatever the planner happened to do that day,
        # and the difference entered every one of the 25 log returns the standard
        # deviation is built from.
        #
        # SQLite guarantees that when min() or max() is the aggregate, every bare
        # column takes its value from the row that matched. That is sufficient
        # HERE only because `underlying_price` is unique within one
        # (symbol, expiry, date) — verified across the whole archive, worst case
        # 1 distinct value — so the remaining tie among that expiry's ~80 strike
        # rows cannot change the answer. Both facts are load-bearing; the
        # guarantee alone would not be enough.
        #
        # ⚠ NEAREST EXPIRY, NOT LATEST PRICE. The front month is fetched first,
        # so this deliberately takes the EARLIER of the candidate readings. The
        # rule is the expiry the rest of the system already works on — the walls,
        # the theses, the alerts and GEX are all front-month only. "The last one fetched"
        # would be sweep order wearing a rule's clothes, which is the
        # arbitrariness this removes. Spot is a property of the stock rather than
        # the contract, so pinning to an expiry creates no discontinuity when the
        # front month rolls.
        def _run(c):
            if as_of_date:
                return pd.read_sql_query(
                    "SELECT MIN(expiry), underlying_price FROM daily_snapshots "
                    "WHERE underlying_symbol = ? AND date <= ? "
                    "GROUP BY date ORDER BY date DESC LIMIT ?",
                    c,
                    params=[underlying_symbol, as_of_date, max_window + 1]
                )
            else:
                return pd.read_sql_query(
                    "SELECT MIN(expiry), underlying_price FROM daily_snapshots "
                    "WHERE underlying_symbol = ? "
                    "GROUP BY date ORDER BY date DESC LIMIT ?",
                    c,
                    params=[underlying_symbol, max_window + 1]
                )

        if conn is not None:
            df = _run(conn)
        else:
            with self._get_historical_connection() as c:
                df = _run(c)

        # Early exit: not even the shortest window is possible. Derived, because
        # a literal here stops matching min(RV_WINDOWS) the moment the tenor
        # moves — which is exactly what just happened to the old `23`.
        #
        # NOT a correctness guard. The per-window check below is already exact,
        # so a short history yields None rather than a value computed from too
        # few returns. This only avoids the pointless work.
        if len(df) < min(RV_WINDOWS) + 1:
            return rv_by_window

        prices = df['underlying_price'].values[::-1]  # ascending chronological

        for window in RV_WINDOWS:
            if len(prices) >= window + 1:
                log_returns = np.diff(np.log(prices[-(window + 1):]))
                rv_by_window[window] = round(np.std(log_returns, ddof=1) * np.sqrt(252) * 100, 2)

        return rv_by_window

    # ------------------------------------------------------------------
    # Main pipeline
    # ------------------------------------------------------------------

    def process_live_snapshot(self, underlying_symbol: str, expiry: str,
                              snapshot: pd.DataFrame = None,
                              expiries_in_cycle: int = None,
                              sweep: str = None):
        """
        Process a snapshot for CM-25 IV analysis.

        In live mode: accumulates per-expiry snapshots in a cycle buffer. Flushes
        and runs CM-25 interpolation once the cycle is complete.

        In backfill mode: accepts a pre-combined DataFrame with an 'expiry' column
        and bypasses the buffer directly.

        Args:
            underlying_symbol: e.g., 'asset_13_IDX_I'
            expiry: current expiry string (live mode); ignored in backfill mode
            snapshot: Optional pre-loaded DataFrame. Backfill bypass triggers when
                      'expiry' is in snapshot.columns.
            expiries_in_cycle: how many expiries the engine ACTUALLY stored this
                      pass, carried on snapshot_ready. Replaces the CSV's
                      number_expiries as the flush condition — see the comment at
                      the buffer. Not consulted in backfill mode.
            sweep: the message's role, 'full' or 'front'. A front-only arrival is
                      not part of any cycle and the buffer ignores it. Not
                      consulted in backfill mode.
        """
        try:
            self._ensure_initialized()

            # Backfill bypass — pre-combined multi-expiry DataFrame
            if snapshot is not None and 'expiry' in snapshot.columns:
                if len(snapshot) == 0:
                    return
                as_of_date = None
                if 'date' in snapshot.columns:
                    as_of_date = str(snapshot['date'].iloc[0])
                if as_of_date is None:
                    as_of_date = str(snapshot['timestamp'].iloc[0])[:10]
                self._run_cm_pipeline(snapshot, underlying_symbol, as_of_date)
                return

            # Live mode: load snapshot if not provided
            if snapshot is None:
                snapshot = self.reader.get_latest_snapshot(underlying_symbol, expiry)

            if snapshot is None or len(snapshot) == 0:
                logger.warning(f"No snapshot for IV: {underlying_symbol} {expiry}")
                return

            # Accumulate. None while the cycle is still filling, and also when
            # the arrival is refused — both leave nothing to do here. See
            # cycle_buffer.py for why the flush condition is what the engine
            # DELIVERED rather than what the CSV asks for.
            cycle = self._buffer.offer(underlying_symbol, expiry, snapshot,
                                       expiries_in_cycle, sweep)
            if cycle is None:
                return

            # IV's own reporting, and structurally different from GEX's: a thin
            # cycle here may simply fail to form the bracket, in which case no
            # row is written at all. That is why the sentence did not move into
            # the shared buffer — one message cannot mean both things.
            if cycle.is_short:
                logger.warning(
                    f"IV short cycle for {underlying_symbol}: running CM-{CM_TENOR_DAYS} on "
                    f"{cycle.expected} of {cycle.configured} configured expiries "
                    f"{cycle.expiries}. If the T1<={CM_TENOR_DAYS}<T2 bracket cannot be "
                    f"formed from these, no row is written — that guard is unchanged, it "
                    f"simply never got to run while the buffer was stalled.")

            as_of_date = str(cycle.combined['timestamp'].iloc[0])[:10]
            self._run_cm_pipeline(cycle.combined, underlying_symbol, as_of_date)

        except Exception as e:
            logger.error(f"Error processing IV for {underlying_symbol} {expiry}: {e}")
            import traceback
            traceback.print_exc()

    def _run_cm_pipeline(self, combined_df: pd.DataFrame,
                           underlying_symbol: str,
                           as_of_date: str):
        """
        VIX-style constant-maturity interpolation over all buffered expiries.

        Finds the bracket pair T1 <= CM_TENOR_DAYS < T2 in trading days,
        interpolates call and put IV independently to that tenor, and writes one
        row per (underlying_symbol, timestamp) to iv_signals.db.

        No row is written if the bracket pair cannot be found.

        ⚠ NO NUMBER APPEARS IN THIS DOCSTRING, deliberately. It read "CM-22"
        throughout the move to 25 — and because the selector below carried the
        same stale literal, this was the only description in the repository that
        accidentally matched the behaviour while the documentation and every log
        line said 25. Naming the constant cannot go stale; naming its value can.

        (An f-string would also keep it current, and was tried. It does not
        work: an f-string is an expression, not a string literal, so __doc__
        comes back None and the docstring silently disappears.)
        """
        # Guard: historical.db is created lazily — engine.py touches its schema at
        # startup and the first 15:30 EOD run fills it. Until it has data there is
        # no RV to read, so skip cleanly instead of throwing "unable to open
        # database file" on the mode=ro open below. Mirrors the existence check in
        # _calculate_realized_volatility.
        if not os.path.exists(self.historical_db):
            logger.warning(
                f"Historical database not found: {self.historical_db} — "
                f"skipping IV/CM-{CM_TENOR_DAYS} for {underlying_symbol} (no RV available yet)"
            )
            return

        signals_conn = None
        hist_conn = None
        try:
            # Held across both cascades and the write, closed in this method's
            # own finally — hence the plain constructors, not the context managers.
            signals_conn = db.connect_rw(self.iv_signals_db)
            hist_conn = db.connect_ro(self.historical_db)

            spot_price = float(combined_df['underlying_price'].iloc[0])
            timestamp = str(combined_df['timestamp'].iloc[0])

            if spot_price <= 0:
                logger.warning(f"Invalid spot price for {underlying_symbol}: {spot_price}")
                return

            snapshot_date = date.fromisoformat(as_of_date)

            # Per-expiry IV extraction
            # entries: (dte, call_iv, call_count, put_iv, put_count, expiry_str)
            entries = []
            for expiry_str, sub_df in combined_df.groupby('expiry'):
                expiry_date = date.fromisoformat(expiry_str)
                dte = temporal.count_trading_days(snapshot_date, expiry_date, _HOLIDAYS)
                if dte <= 0:
                    continue

                strike_below, strike_above = self._get_bracket_strikes(sub_df, spot_price)
                if strike_below is None or strike_above is None:
                    continue

                # ⚠ FRACTIONAL trading days, NOT the integer `dte` above.
                #
                # They count the same interval and differ only by the intraday
                # fraction, which makes substituting one for the other a very
                # easy mistake with a very quiet symptom: the vega would be right
                # at 09:15 and wrong for every minute after it.
                #
                # `dte` is integer because it SELECTS the CM bracket
                # (T1 < tenor < T2) — a selection wants a whole day. `t_years`
                # is fractional because it MEASURES vega, which moves with the
                # clock. Do not unify them.
                t_years = temporal.days_remaining(
                    timestamp, expiry_str, _HOLIDAYS, _HOLIDAYS_NP) / 252.0

                call_iv, call_count = self._extract_side_iv(
                    sub_df, strike_below, strike_above, 'CE',
                    spot_price, t_years)
                put_iv, put_count = self._extract_side_iv(
                    sub_df, strike_below, strike_above, 'PE',
                    spot_price, t_years)

                if call_iv is None and put_iv is None:
                    continue

                entries.append((dte, call_iv, call_count, put_iv, put_count, expiry_str))

            if not entries:
                logger.debug(
                    f"No usable expiry entries for CM-{CM_TENOR_DAYS}: {underlying_symbol}")
                return

            entries.sort(key=lambda x: x[0])
            dtes = [e[0] for e in entries]

            # Find bracket: T1 = largest DTE < tenor, T2 = smallest DTE > tenor.
            #
            # ⚠ THE SELECTOR AND THE WEIGHTS MUST READ ONE CONSTANT. Never write
            # a literal here.
            #
            # These two predicates were `< 22` / `> 22` while w1/w2 below used
            # CM_TENOR_DAYS = 25, and that single divergence caused BOTH of the
            # failures this pairing exists to prevent:
            #
            #   1. It made the 22 -> 25 move inert. The bracket needs an expiry
            #      with DTE below the tenor, and the front month is the shortest
            #      thing collected — extra expiries are always longer-dated, so
            #      none can supply one. Front month at 22-24 DTE meant no T1 and
            #      NO ROW FOR ANY ASSET. Measured from data/holidays.txt: 12 such
            #      sessions in 2026 at an effective 22, against 1 at 25.
            #
            #   2. It made w1 NEGATIVE whenever T2 landed between 22 and 25 —
            #      extrapolation past T2, reported as an interpolated CM reading.
            #      Only the fully-negative variance is guarded, so the range
            #      before it was a silently wrong number.
            #
            # Coupled, T1 <= tenor < T2 forces w1 into (0, 1] and w2 into [0, 1)
            # summing to 1, so the second failure is unreachable by construction
            # rather than by luck of the expiry spacing.
            #
            # ⚠ THE BOUNDS ARE ASYMMETRIC ON PURPOSE — T1 inclusive, T2 STRICT.
            # Making T2 inclusive too is the obvious tidy-up and it is a defect:
            # an expiry at exactly the tenor would then be selected as BOTH legs,
            # T2 - T1 == 0, and w1 raises ZeroDivisionError into the broad except
            # below — no row, logged as a generic pipeline error, i.e. the same
            # silent blackout this block exists to prevent. Measured over the
            # 2026-27 calendar: 24 such clashes if symmetrised, 0 as written.
            #
            # ⚠ T1 IS INCLUSIVE because an expiry sitting exactly on the tenor IS
            # the quantity being estimated. It yields w1 = 1, w2 = 0 and returns
            # that leg's IV exactly — zero estimator error, not merely small.
            # Rejecting it and rebuilding the same number from two neighbours is
            # strictly worse, and it is not rare: over 2026, 12 sessions have some
            # tracked expiry at exactly 25 DTE, and on 11 of them it is NOT the
            # front month, so a row was already being written from a worse
            # bracket. On 2026-08-24 the strict form interpolated the 25-day IV
            # from a ONE-day contract and a 43-day one.
            #
            # The inclusive bound also takes 2026 from one lost session to none —
            # the same coverage tenor 26 would buy, without the arbitrary
            # constant. Verified zero lost across 2026-2029.
            #
            # Frozen by tests/test_cm_expiry_bracket.py.
            t1_entry = None
            t2_entry = None
            for e in entries:
                if e[0] <= CM_TENOR_DAYS:
                    t1_entry = e   # keep updating — want the largest at or below
            for e in entries:
                if e[0] > CM_TENOR_DAYS:
                    t2_entry = e   # first match — smallest strictly above
                    break

            if t1_entry is None or t2_entry is None:
                logger.warning(
                    f"CM-{CM_TENOR_DAYS} bracket unavailable for {underlying_symbol} "
                    f"at {as_of_date}: DTEs={dtes}"
                )
                return

            T1, call_iv_t1, call_count_t1, put_iv_t1, put_count_t1, exp_t1 = t1_entry
            T2, call_iv_t2, call_count_t2, put_iv_t2, put_count_t2, exp_t2 = t2_entry

            w1 = (T2 - CM_TENOR_DAYS) / (T2 - T1)
            w2 = (CM_TENOR_DAYS - T1) / (T2 - T1)

            def _cm(iv_t1, iv_t2):
                """VIX-style interpolation of TOTAL VARIANCE to the fixed tenor."""
                if iv_t1 is None or iv_t2 is None:
                    return None
                var_t1 = (iv_t1 / 100) ** 2 * T1 / 252
                var_t2 = (iv_t2 / 100) ** 2 * T2 / 252
                cm_var = var_t1 * w1 + var_t2 * w2
                if cm_var <= 0:
                    return None
                return (cm_var * 252 / CM_TENOR_DAYS) ** 0.5 * 100

            cm_call_iv = _cm(call_iv_t1, call_iv_t2)
            cm_put_iv  = _cm(put_iv_t1,  put_iv_t2)

            if cm_call_iv is None and cm_put_iv is None:
                logger.debug(f"Both sides skipped for CM-{CM_TENOR_DAYS}: {underlying_symbol}")
                return

            call_option_count = (
                (call_count_t1 if call_iv_t1 is not None else 0) +
                (call_count_t2 if call_iv_t2 is not None else 0)
            )
            put_option_count = (
                (put_count_t1 if put_iv_t1 is not None else 0) +
                (put_count_t2 if put_iv_t2 is not None else 0)
            )

            rv_by_window = self._calculate_realized_volatility(
                underlying_symbol, as_of_date, conn=hist_conn)
            # The spread needs the tenor-matched RV specifically. The other three
            # windows are display-only and their absence is not a reason to stop.
            if rv_by_window.get(SPREAD_RV_WINDOW) is None:
                logger.debug(
                    f"No RV data for {underlying_symbol} — need "
                    f"{SPREAD_RV_WINDOW + 1}+ prices in historical.db")
                return

            empty_cascade = self._empty_spread_cascade()

            call_cascade = (self._compute_spread_cascade(underlying_symbol, 'CE', as_of_date, signals_conn)
                            if cm_call_iv is not None else empty_cascade)
            put_cascade  = (self._compute_spread_cascade(underlying_symbol, 'PE', as_of_date, signals_conn)
                            if cm_put_iv  is not None else empty_cascade)

            # The z at every tier, each against its own matched RV. No alert and
            # no confidence are stored: IV/RV fires nothing, so OVERPRICED and
            # UNDERPRICED are a RENDERING of these numbers and are derived at
            # display time by iv_rules.classify.
            call_z = self._z_by_tier(cm_call_iv, rv_by_window, call_cascade)
            put_z  = self._z_by_tier(cm_put_iv,  rv_by_window, put_cascade)

            expiry_diagnostic = ','.join(sorted([exp_t1, exp_t2]))

            def _r4(x):
                return round(x, 4) if x is not None else None

            call_vvol_dict = self._compute_vvol_cascade(underlying_symbol, 'CE', as_of_date, signals_conn)
            put_vvol_dict  = self._compute_vvol_cascade(underlying_symbol, 'PE', as_of_date, signals_conn)

            signal_dict = {
                'underlying_symbol': underlying_symbol,
                'timestamp': timestamp,
                'expiry': expiry_diagnostic,
                'spot_price': round(spot_price, 2),
                'call_iv': round(cm_call_iv, 2) if cm_call_iv is not None else None,
                'put_iv':  round(cm_put_iv,  2) if cm_put_iv  is not None else None,
                'call_option_count': call_option_count,
                'put_option_count':  put_option_count,
            }

            # ⚠ EVERY GENERATED COLUMN IS WRITTEN FROM THE SAME LIST THE DDL USED.
            # _store_signal builds its INSERT from these keys, so a name that is
            # not in the schema RAISES — but a name MISSING here is a column that
            # exists, is computed every snapshot, and is silently never written.
            # That is the failure worth designing out.
            for window in RV_WINDOWS:
                signal_dict[f'rv_{window}'] = rv_by_window.get(window)

            for tier in self.LOOKBACK_TIERS:
                signal_dict[f'call_vvol_{tier}'] = _r4(call_vvol_dict.get(tier))
                signal_dict[f'put_vvol_{tier}'] = _r4(put_vvol_dict.get(tier))
                signal_dict[f'call_z_{tier}'] = _r4(call_z[tier])
                signal_dict[f'put_z_{tier}'] = _r4(put_z[tier])

            self._store_signal(signal_dict, conn=signals_conn)

            # The log reports the SAME four numbers per side that the row stores.
            # It deliberately does not pick a tier: reintroducing a winner here
            # would put a number in the log that appears nowhere in the data.
            # Classification is iv_rules.classify, the one rule the display also
            # uses, so a log line cannot contradict a badge.
            def _fmt(z_by_tier: Dict[int, Optional[float]]) -> str:
                return ' '.join(
                    f"{t}d={z_by_tier[t]:+.2f}" if z_by_tier[t] is not None
                    else f"{t}d=—"
                    for t in self.LOOKBACK_TIERS)

            extreme = [f"CE {t}d {iv_rules.classify(call_z[t])[0]}"
                       for t in self.LOOKBACK_TIERS
                       if iv_rules.classify(call_z[t])[0]]
            extreme += [f"PE {t}d {iv_rules.classify(put_z[t])[0]}"
                        for t in self.LOOKBACK_TIERS
                        if iv_rules.classify(put_z[t])[0]]

            rv_log = rv_by_window.get(SPREAD_RV_WINDOW)
            head = f"{underlying_symbol} [{exp_t1}→{exp_t2}] T1={T1}d T2={T2}d"

            if extreme:
                logger.info(
                    f"IV EXTREME: {head} — {' | '.join(extreme)} "
                    f"(CE z: {_fmt(call_z)} · PE z: {_fmt(put_z)} · "
                    f"RV{SPREAD_RV_WINDOW}={rv_log:.1f}%)")
            else:
                logger.debug(
                    f"IV CM-{CM_TENOR_DAYS}: {head} — CE z: {_fmt(call_z)} · "
                    f"PE z: {_fmt(put_z)} · RV{SPREAD_RV_WINDOW}={rv_log:.1f}%")

        except Exception as e:
            logger.error(
                f"Error in CM-{CM_TENOR_DAYS} pipeline for {underlying_symbol}: {e}")
            import traceback
            traceback.print_exc()
        finally:
            if signals_conn is not None:
                signals_conn.close()
            if hist_conn is not None:
                hist_conn.close()

    # ------------------------------------------------------------------
    # Storage
    # ------------------------------------------------------------------

    def _store_signal(self, signal_dict: Dict, conn=None):
        """Store IV signal to iv_signals.db"""
        def _write(c):
            columns = ', '.join(signal_dict.keys())
            placeholders = ', '.join(['?'] * len(signal_dict))
            c.execute(
                f"INSERT OR REPLACE INTO iv_signals ({columns}) VALUES ({placeholders})",
                list(signal_dict.values())
            )
            c.commit()
            logger.debug(f"Stored IV signal for {signal_dict['underlying_symbol']}")

        try:
            if conn is not None:
                _write(conn)
            else:
                with self._get_signals_connection() as c:
                    _write(c)
        except sqlite3.Error as e:
            logger.error(f"Failed to store IV signal: {e}")
            raise
