"""
Quantitative OI Component Scoring Engine
Calculates Components 1-15 from stored options data

Clean architecture:
- Read: options_database.db (read-only)
- Write: component_scores.db (exclusive)
- Zero coupling to engine.py
"""

import math
import sqlite3
import pandas as pd
from datetime import date, datetime, timedelta, time as dtime
from typing import Dict, Optional
import logging
import os
import json
from contextlib import contextmanager

from config.asset_config import get_assets_df, underlying_symbol
# Aliased: `conviction` is also a local variable name throughout the shift
# functions below, and a bare `from analytics import conviction` would be
# shadowed by those assignments inside their own scope.
from store import db
from analytics import conviction as analytics_conviction
# Imported as a MODULE, matching `conviction` above. (Until 2026-11-14 three of
# its names were also local variables at their call sites here, which made
# `from analytics.temporal import ...` a shadowing trap; those locals went with
# the urgency and freshness curves.)
from analytics import temporal
from market.strikes import offset_map
from market.timeblocks import time_block
# The holiday file's owner, directly. This used to arrive via a re-export in
# utils.py, which gave load_holidays two import paths; that shim died with the
# split.
from market.market_calendar import load_holidays
from store import thesis_store

# Module-level logger only. This module is a LIBRARY — it must never call
# logging.basicConfig() at import time. Doing so installs a handler on the root
# logger, which makes the importing entry point's own basicConfig() a silent
# no-op: that is precisely why oi_daemon.py's FileHandler was discarded and
# data/logs/oi_daemon.log sat at 0 bytes, hiding the scorer's warnings.
# Standalone use configures logging in the __main__ block at the bottom.
logger = logging.getLogger(__name__)


# The loader lives in market.market_calendar — it was byte-identical here and in iv_calculator.
# _HOLIDAYS stays a module-level name: tests/test_cycle_detection.py imports it.
# Its numpy counterpart (_HOLIDAYS_NP) went with the urgency and freshness curves
# on 2026-11-14 — count_trading_days takes the plain set.
_HOLIDAYS: frozenset = load_holidays()

# TRADING_HOURS_PER_DAY moved to analytics/temporal.py with the maths that uses
# it. Its only three uses here were inside the six temporal methods extracted on
# 2026-08-05, and nothing else in the project imports it, so re-importing it
# would bind a name no line reads.


# Every column of component_scores, in one list. The schema below spells each
# one out; this list is what the scorer is allowed to store.
_SCORE_BASE_COLUMNS = (
    'timestamp', 'underlying_symbol', 'expiry',
    'total_call_oi', 'total_put_oi', 'pcr',
    'call_highest_strike', 'call_second_highest_strike',
    'put_highest_strike', 'put_second_highest_strike',
    'call_1st_offset', 'call_2nd_offset', 'put_1st_offset', 'put_2nd_offset',
    'call_wall_tied', 'put_wall_tied',
    'call_ratio', 'put_ratio',
    'call_conviction', 'put_conviction', 'combined_conviction',
    'call_streak', 'put_streak',
    'days_to_expiry', 'call_days_since_shift', 'put_days_since_shift',
)

# ⚠ THE FILTER THAT FAILS SILENTLY.
#
# _calculate_snapshot_scores ends with
#     {k: v for k, v in scores.items() if k in ALLOWED_SCORE_COLUMNS}
# so a key NOT in this set is dropped with no error: the value is computed on
# every snapshot and never written, and nothing says so. A column added to the
# schema must be added to _SCORE_BASE_COLUMNS too.
ALLOWED_SCORE_COLUMNS = frozenset(_SCORE_BASE_COLUMNS)


def scores_schema_sql() -> str:
    """
    DDL for component_scores — every column written out.

    The PK is (underlying_symbol, expiry, timestamp) because the dashboard
    selects by the actual expiry.
    """
    return '''
                CREATE TABLE IF NOT EXISTS component_scores (
                    timestamp           TIMESTAMP NOT NULL,
                    underlying_symbol   TEXT NOT NULL,
                    expiry              TEXT NOT NULL,

                    -- OI totals and PCR
                    total_call_oi       INTEGER,
                    total_put_oi        INTEGER,
                    pcr                 REAL,

                    -- Highest OI strikes (read by hit_trigger_daemon)
                    call_highest_strike        REAL,
                    call_second_highest_strike REAL,
                    put_highest_strike         REAL,
                    put_second_highest_strike  REAL,

                    -- Each wall's distance from the price on this snapshot's own
                    -- strike list: +1 the first strike at or above the price,
                    -- -1 the one below, no 0; NULL for a wall not on the list
                    call_1st_offset            INTEGER,
                    call_2nd_offset            INTEGER,
                    put_1st_offset             INTEGER,
                    put_2nd_offset             INTEGER,

                    -- Exact-tie flags, copied from oi_ratios: 1 when another window
                    -- strike shares the wall's OI, so the wall was decided by the
                    -- incumbency rule rather than by OI alone (2026-11-14)
                    call_wall_tied             INTEGER,
                    put_wall_tied              INTEGER,

                    -- 2nd wall qualification ratio
                    call_ratio          REAL,
                    put_ratio           REAL,

                    -- Shift conviction: ±streak per side, and their mean (the
                    -- NET streak). The 0-10 confidence curve went 2026-11-14.
                    call_conviction         REAL,
                    put_conviction          REAL,
                    combined_conviction     REAL,
                    call_streak             INTEGER,
                    put_streak              INTEGER,

                    -- Trading-day counts, stored as measurements. No multiplier
                    -- and no score since 2026-11-14 (analytics.temporal).
                    days_to_expiry          INTEGER,   -- today exclusive .. expiry inclusive; 0 on expiry day
                    call_days_since_shift   INTEGER,   -- 0 on the shift day; NULL when no live thesis
                    put_days_since_shift    INTEGER,

                    PRIMARY KEY (underlying_symbol, expiry, timestamp)
                );

                CREATE INDEX IF NOT EXISTS idx_scores_symbol_time
                ON component_scores(underlying_symbol, timestamp DESC);

                CREATE INDEX IF NOT EXISTS idx_scores_expiry
                ON component_scores(expiry);
'''


class ComponentCalculator:
    """
    Quantitative OI Component Scoring Engine

    Reads from: options_database.db (read-only)
    Writes to: component_scores.db (exclusive)
    """

    def __init__(self,
                 source_db: str = "data/options_database.db",
                 scores_db: str = "data/component_scores.db",
                 theses_db: str = "data/theses.db"):
        """
        Initialize component calculator

        Args:
            source_db: Path to options_database.db (read-only)
            scores_db: Path to component_scores.db (write)
            theses_db: Path to theses.db (write) — thesis lifecycle + shift log.
                     Threaded explicitly into every thesis_store call below. It
                     CANNOT be redirected by setting thesis_store.DB_PATH: those
                     functions declare `db_path: str = DB_PATH`, and Python binds
                     a default argument once at def time, so the module attribute
                     is already captured. Patching it writes to the production
                     file and the test still passes.
        """
        self.source_db = source_db
        self.scores_db = scores_db
        # MUST be set before init_schema() below, which opens it.
        self.theses_db = theses_db

        # Verify source database exists
        if not os.path.exists(self.source_db):
            raise FileNotFoundError(f"Source database not found: {self.source_db}")

        # Initialize databases
        self._init_scores_database()
        thesis_store.init_schema(self.theses_db)   # thesis + shift row storage

        # Load asset metadata (strike intervals, etc.)
        self.asset_metadata = self._load_asset_metadata()

        # The scorer holds NO state between snapshots and reads NOTHING it wrote.

        logger.info(f"ComponentCalculator initialized")
        logger.info(f"Source DB: {self.source_db}")
        logger.info(f"Scores DB: {self.scores_db}")
        logger.info(f"Loaded metadata for {len(self.asset_metadata)} assets")

    def _load_asset_metadata(self) -> Dict:
        """
        Load asset metadata from assets_select.csv

        Returns dict mapping underlying_symbol to metadata:
        {
            'asset_13_IDX_I': {'strike_interval': 50.0},
            'asset_25_IDX_I': {'strike_interval': 100.0},
            ...
        }

        Raises:
            FileNotFoundError: If CSV file doesn't exist
            ValueError: If required columns missing or strike_size is invalid
        """
        metadata = {}
        csv_path = "assets/assets_select.csv"  # informational; data comes from asset_config

        df = get_assets_df()

        for idx, row in df.iterrows():
            sym = underlying_symbol(row['asset_id'], row['segment_code'])

            # Get strike_size - MUST be valid, no defaults
            strike_size = row['strike_size']

            if pd.isna(strike_size) or strike_size == '':
                raise ValueError(
                    f"Missing strike_size for {sym} (row {idx}) in {csv_path}. "
                    f"No defaults allowed - populate CSV with correct values."
                )

            try:
                strike_interval = float(strike_size)
            except (ValueError, TypeError) as e:
                raise ValueError(
                    f"Invalid strike_size '{strike_size}' for {sym} (row {idx}) in {csv_path}: {e}"
                )

            if strike_interval <= 0:
                raise ValueError(
                    f"Invalid strike_size {strike_interval} for {sym} (row {idx}). "
                    f"Must be positive number."
                )

            metadata[sym] = {
                'strike_interval': strike_interval,
                'asset_name': row.get('asset_name', sym),
                'exchange': str(row.get('exchange', 'NSE')).strip().upper(),
            }

        logger.info(f"Loaded strike intervals for {len(metadata)} assets from {csv_path}")
        return metadata

    @contextmanager
    def _get_source_connection(self):
        """Read-only connection to options_database.db. db.py owns the settings."""
        with db.read_only(self.source_db) as conn:
            yield conn

    @contextmanager
    def _get_scores_connection(self):
        """
        Read-write connection to component_scores.db. db.py owns the settings.

        The old body caught sqlite3.IntegrityError and sqlite3.Error in two
        separate branches that did exactly the same thing — IntegrityError is a
        subclass of Error, so the first was unreachable in effect. db.read_write
        has one handler covering both. _store_scores still catches IntegrityError
        itself, which is where the duplicate-row message is actually produced.
        """
        with db.read_write(self.scores_db) as conn:
            yield conn

    def _init_scores_database(self):
        """Initialize scores database schema if not already present."""
        with self._get_scores_connection() as conn:
            conn.executescript(scores_schema_sql())

        logger.info("Scores database initialized successfully")

    def calculate_all_scores(self, underlying_symbol: str, expiry: str):
        """
        Calculate all component scores for an asset/expiry

        Processes all snapshots in temporal order, calculating scores
        for each consecutive snapshot pair.

        Args:
            underlying_symbol: Asset symbol (e.g., 'asset_13_IDX_I')
            expiry: Expiry date (e.g., '2025-10-07')
        """
        logger.info(f"Starting score calculation for {underlying_symbol} {expiry}")

        # Fetch all snapshots ordered by time
        snapshots_data = self._fetch_all_snapshots(underlying_symbol, expiry)

        if snapshots_data.empty:
            logger.warning(f"No snapshots found for {underlying_symbol} {expiry}")
            return

        # Get unique timestamps
        timestamps = sorted(snapshots_data['timestamp'].unique())
        logger.info(f"Found {len(timestamps)} snapshots to process")

        # Thesis state lives in theses.db and is written by _process_shift_for_side
        # as each shift is detected — nothing to load up front or save afterwards.

        # Process each consecutive pair of snapshots
        for i in range(1, len(timestamps)):
            prev_timestamp = timestamps[i - 1]
            curr_timestamp = timestamps[i]

            prev_snapshot = snapshots_data[snapshots_data['timestamp'] == prev_timestamp]
            curr_snapshot = snapshots_data[snapshots_data['timestamp'] == curr_timestamp]

            logger.debug(f"Processing snapshot pair: {prev_timestamp} -> {curr_timestamp}")

            # Calculate all component scores for this snapshot pair
            scores = self._calculate_snapshot_scores(
                prev_snapshot,
                curr_snapshot,
                underlying_symbol,
                expiry
            )

            # None means the pair could not be scored — store nothing rather
            # than a row whose NULL walls would misrepresent the asset's state.
            if scores is not None:
                self._store_scores(scores)

        logger.info(f"Completed score calculation for {underlying_symbol} {expiry}")
        logger.info(f"Processed {len(timestamps) - 1} snapshot pairs")

    def process_live_snapshot(self, underlying_symbol: str, expiry: str):
        """
        Process a single new snapshot incrementally for live market use

        This method is called by the ZMQ subscriber daemon when a new snapshot
        arrives. It reads the latest snapshot from database, calculates scores
        against the previous snapshot, and stores results.

        Called once per snapshot: during the session each asset's front expiry
        arrives once a sweep, about every 7.4 minutes.

        Args:
            underlying_symbol: Asset symbol (e.g., 'asset_13_IDX_I')
            expiry: Expiry date (e.g., '2025-10-07')
        """
        source_conn = None
        try:
            # Held across the whole scoring pass and closed in this method's
            # finally, so a plain constructor rather than the context manager.
            source_conn = db.connect_ro(self.source_db)

            # Get latest snapshot from database
            latest_snapshot = self._get_latest_snapshot(underlying_symbol, expiry, source_conn)

            if latest_snapshot is None:
                logger.warning(f"No snapshot found for {underlying_symbol} {expiry}")
                return

            # Validate snapshot completeness
            if not self._validate_snapshot_completeness(latest_snapshot):
                logger.warning(f"Incomplete snapshot - skipping: {underlying_symbol} {expiry}")
                return

            # Get previous snapshot
            prev_snapshot = self._get_previous_snapshot(underlying_symbol, expiry, source_conn)

            if prev_snapshot is None:
                logger.info(f"First snapshot for {underlying_symbol} {expiry} - no scores to calculate")
                return

            # Calculate all component scores for this snapshot pair.
            # Thesis rows are written by _process_shift_for_side as shifts are
            # detected — no load/save round trip.
            scores = self._calculate_snapshot_scores(
                prev_snapshot,
                latest_snapshot,
                underlying_symbol,
                expiry,
                source_conn=source_conn,
            )

            # None means the snapshot could not be scored (the warning has
            # already been logged). Store nothing and do not claim success —
            # the previous good row stays newest, so hit_trigger_daemon keeps
            # monitoring this asset on its last real levels.
            if scores is None:
                return

            # Store scores to database
            self._store_scores(scores)

            logger.info(f"✓ Processed {underlying_symbol} {expiry}")

        except Exception as e:
            logger.error(f"Error processing live snapshot for {underlying_symbol} {expiry}: {e}")
            import traceback
            traceback.print_exc()
        finally:
            if source_conn is not None:
                source_conn.close()

    def _get_latest_snapshot(self, underlying_symbol: str, expiry: str,
                             conn=None) -> Optional[pd.DataFrame]:
        """
        Get the most recent complete snapshot from options_database

        Returns all strikes for the latest timestamp.
        Returns None if no snapshot exists.
        """
        def _run(c):
            query = """
                SELECT timestamp, strike, option_type, oi, volume, iv, underlying_price,
                       is_highest_call_oi, is_second_highest_call_oi,
                       is_highest_put_oi, is_second_highest_put_oi
                FROM options_data
                WHERE underlying_symbol = ? AND expiry = ?
                  AND timestamp = (SELECT MAX(timestamp) FROM options_data
                                   WHERE underlying_symbol = ? AND expiry = ?)
                ORDER BY strike ASC
            """
            df = pd.read_sql_query(
                query, c, params=[underlying_symbol, expiry, underlying_symbol, expiry])
            return df if len(df) > 0 else None

        if conn is not None:
            return _run(conn)
        with self._get_source_connection() as c:
            return _run(c)

    def _get_previous_snapshot(self, underlying_symbol: str, expiry: str,
                               conn=None) -> Optional[pd.DataFrame]:
        """
        Get the second-most-recent snapshot from options_database.
        Returns None if fewer than 2 snapshots exist.
        """
        def _run(c):
            query = """
                SELECT timestamp, strike, option_type, oi, volume, iv, underlying_price,
                       is_highest_call_oi, is_second_highest_call_oi,
                       is_highest_put_oi, is_second_highest_put_oi
                FROM options_data
                WHERE underlying_symbol = ? AND expiry = ?
                  AND timestamp = (
                      SELECT DISTINCT timestamp FROM options_data
                      WHERE underlying_symbol = ? AND expiry = ?
                      ORDER BY timestamp DESC
                      LIMIT 1 OFFSET 1
                  )
                ORDER BY strike ASC
            """
            df = pd.read_sql_query(
                query, c, params=[underlying_symbol, expiry, underlying_symbol, expiry])
            return df if len(df) > 0 else None

        if conn is not None:
            return _run(conn)
        with self._get_source_connection() as c:
            return _run(c)

    def _validate_snapshot_completeness(self, snapshot: pd.DataFrame) -> bool:
        """
        Validate that snapshot has all required data for score calculation

        Checks:
        - Has both CE and PE option types
        - Has OI markings (highest and 2nd highest for both sides)

        Incomplete snapshots are skipped to prevent incorrect calculations.

        Args:
            snapshot: DataFrame representing single snapshot

        Returns:
            True if complete, False if incomplete
        """
        if len(snapshot) == 0:
            logger.warning("Empty snapshot")
            return False

        # Check 1: Has both call and put data
        option_types = snapshot['option_type'].unique()
        if 'CE' not in option_types:
            logger.warning("Missing call options in snapshot")
            return False
        if 'PE' not in option_types:
            logger.warning("Missing put options in snapshot")
            return False

        # Check 2: Has OI markings for calls
        call_data = snapshot[snapshot['option_type'] == 'CE']
        if not call_data['is_highest_call_oi'].any():
            logger.warning("No highest call OI marked")
            return False
        if not call_data['is_second_highest_call_oi'].any():
            logger.warning("No 2nd highest call OI marked")
            return False

        # Check 3: Has OI markings for puts
        put_data = snapshot[snapshot['option_type'] == 'PE']
        if not put_data['is_highest_put_oi'].any():
            logger.warning("No highest put OI marked")
            return False
        if not put_data['is_second_highest_put_oi'].any():
            logger.warning("No 2nd highest put OI marked")
            return False

        return True

    def _fetch_all_snapshots(self, underlying_symbol: str, expiry: str) -> pd.DataFrame:
        """
        Fetch all snapshots for an asset/expiry from source database

        Returns DataFrame with columns:
        - timestamp, strike, option_type, oi, volume, iv, underlying_price
        - is_highest_call_oi, is_second_highest_call_oi, is_highest_put_oi, is_second_highest_put_oi
        """
        with self._get_source_connection() as conn:
            query = """
                SELECT
                    timestamp, strike, option_type, oi, volume, iv, underlying_price,
                    is_highest_call_oi, is_second_highest_call_oi,
                    is_highest_put_oi, is_second_highest_put_oi
                FROM options_data
                WHERE underlying_symbol = ? AND expiry = ?
                ORDER BY timestamp ASC, strike ASC
            """
            df = pd.read_sql_query(query, conn, params=[underlying_symbol, expiry])

        logger.info(f"Fetched {len(df)} rows for {underlying_symbol} {expiry}")
        return df

    def _fetch_oi_ratios(self, underlying_symbol: str, expiry: str, timestamp: str,
                         conn=None) -> Dict:
        """
        Fetch OI ratios for a specific snapshot from oi_ratios table

        Returns dict with:
        - call_ratio, put_ratio
        - call_highest_strike, call_second_highest_strike
        - put_highest_strike, put_second_highest_strike
        - call_wall_tied, put_wall_tied — the exact-tie flags (2026-11-14)
        """
        def _run(c):
            query = """
                SELECT
                    call_ratio, put_ratio,
                    call_highest_strike, call_second_highest_strike,
                    put_highest_strike, put_second_highest_strike,
                    call_wall_tied, put_wall_tied
                FROM oi_ratios
                WHERE underlying_symbol = ? AND expiry = ? AND timestamp = ?
            """
            row = c.execute(query, [underlying_symbol, expiry, timestamp]).fetchone()
            if row:
                return {
                    'call_ratio': row[0],
                    'put_ratio': row[1],
                    'call_highest_strike': row[2],
                    'call_second_highest_strike': row[3],
                    'put_highest_strike': row[4],
                    'put_second_highest_strike': row[5],
                    'call_wall_tied': row[6],
                    'put_wall_tied': row[7],
                }
            return None

        if conn is not None:
            return _run(conn)
        with self._get_source_connection() as c:
            return _run(c)

    def _calculate_snapshot_scores(self,
                                   prev_snapshot: pd.DataFrame,
                                   curr_snapshot: pd.DataFrame,
                                   underlying_symbol: str,
                                   expiry: str,
                                   source_conn=None) -> Optional[Dict]:
        """
        Calculate all component scores for a snapshot pair

        Returns dict with all calculated scores, or None when the snapshot
        cannot be scored — in which case the caller must store NOTHING.
        """
        curr_timestamp = curr_snapshot['timestamp'].iloc[0]

        # ── HARD SESSION GATE ─────────────────────────────────────────────────
        # Outside 09:15:00–15:29:59 this snapshot is not scored AT ALL. Nothing
        # is stored, and — critically — nothing is mutated.
        #
        # THIS MUST STAY AT THE TOP. Thesis writes happen below, inside
        # _calc_shift_conviction -> _process_shift_for_side (open/strengthen/reverse).
        # Gating any further down — below the thesis writes — would advance
        # thesis state and then throw the score row away, leaving a story opened
        # with nothing recording it.
        #
        # The snapshot is not lost: shift detection compares options_data /
        # oi_ratios rows, not component_scores rows, so a wall move here is
        # picked up by the next in-session snapshot instead. A gap in
        # component_scores is safe — every reader takes MAX(timestamp) or buckets
        # by time, and nothing computes deltas between consecutive rows.
        block = time_block(curr_timestamp)
        if block is None:
            logger.debug(
                f"Out of session — not scored: {underlying_symbol} {expiry} "
                f"{curr_timestamp}"
            )
            return None

        # Initialize scores dict
        scores = {
            'timestamp': curr_timestamp,
            'underlying_symbol': underlying_symbol,
            'expiry': expiry
        }

        # OI totals and PCR — from the current snapshot alone, no comparison.
        totals = self._calc_snapshot_totals(curr_snapshot)
        scores.update(totals)

        # Fetch OI ratios for current and previous snapshots
        curr_ratios = self._fetch_oi_ratios(underlying_symbol, expiry, curr_timestamp, source_conn)
        prev_timestamp = prev_snapshot['timestamp'].iloc[0]
        prev_ratios = self._fetch_oi_ratios(underlying_symbol, expiry, prev_timestamp, source_conn)

        if not curr_ratios:
            # NOTHING is stored for this snapshot. Returning the partially-built
            # dict here used to write a row with NULL wall strikes and NULL
            # conviction — which does not read as "incomplete", it reads as
            # "this asset has no thesis and no walls", a specific claim that is
            # false. It also fed a NULL strike to hit_trigger_daemon, where
            # round(None, 2) raised and emptied the critical-levels map for
            # EVERY asset. Callers must check for None before storing.
            logger.warning(f"No OI ratios found for {curr_timestamp}")
            return None

        # Store highest OI strikes
        scores['call_highest_strike'] = curr_ratios['call_highest_strike']
        scores['call_second_highest_strike'] = curr_ratios['call_second_highest_strike']
        scores['put_highest_strike'] = curr_ratios['put_highest_strike']
        scores['put_second_highest_strike'] = curr_ratios['put_second_highest_strike']

        # Each wall's DISTANCE from the price — the "(ATM+2)" beside each wall in
        # the detail panel's Total OI card. Counted on this snapshot's own strike
        # list (market.strikes.offset_map): +1 is the first strike at or above the
        # price, -1 the one below it, and there is no 0. A wall that is not on the
        # list — a missing wall is stored as strike 0.0 — gets None, and the card
        # then shows the strike alone.
        #
        # ⚠ These four names are BASE columns (_SCORE_BASE_COLUMNS above). The
        # return below keeps only listed columns and drops everything else
        # silently, so a name missing from that list would be a distance computed
        # on every snapshot and never stored. tests/test_wall_offsets.py checks a
        # stored row end to end.
        off_map = offset_map(sorted(curr_snapshot['strike'].unique()),
                             float(curr_snapshot['underlying_price'].iloc[0]))
        for col, key in (('call_1st_offset', 'call_highest_strike'),
                         ('call_2nd_offset', 'call_second_highest_strike'),
                         ('put_1st_offset',  'put_highest_strike'),
                         ('put_2nd_offset',  'put_second_highest_strike')):
            scores[col] = off_map.get(curr_ratios[key])

        # Whether each wall was decided by the incumbency tie rule (2026-11-14).
        scores['call_wall_tied'] = curr_ratios['call_wall_tied']
        scores['put_wall_tied'] = curr_ratios['put_wall_tied']

        # 2nd wall qualification ratios
        scores['call_ratio'] = curr_ratios.get('call_ratio')
        scores['put_ratio']  = curr_ratios.get('put_ratio')

        # Days to expiry — an integer count of trading days from today (exclusive)
        # to expiry (inclusive), so it reads 0 on expiry day and 1 the day before.
        # A measurement stored beside the row and nothing more: the urgency
        # multiplier it replaces, and the score that multiplier scaled, were
        # deleted on 2026-11-14. _HOLIDAYS is passed in because analytics/ does
        # no I/O — this module keeps owning the holidays file read.
        scores['days_to_expiry'] = temporal.count_trading_days(
            date.fromisoformat(str(curr_timestamp)[:10]),
            date.fromisoformat(expiry), _HOLIDAYS)

        shift_scores = self._calc_shift_conviction(
            prev_snapshot,
            curr_snapshot,
            prev_ratios,
            curr_ratios,
            curr_timestamp,
            underlying_symbol,
            expiry
        )
        scores.update(shift_scores)

        return {k: v for k, v in scores.items() if k in ALLOWED_SCORE_COLUMNS}

    # ============================================================================
    # COMPONENT CALCULATION METHODS
    # ============================================================================

    def _calc_snapshot_totals(self, snapshot: pd.DataFrame) -> Dict:
        """
        Total call OI, total put OI, and PCR.

        Single snapshot calculation (no comparison needed).
        """
        # Separate calls and puts
        calls = snapshot[snapshot['option_type'] == 'CE']
        puts = snapshot[snapshot['option_type'] == 'PE']

        total_call_oi = int(calls['oi'].sum())
        total_put_oi = int(puts['oi'].sum())

        # Put/call ratio
        pcr = total_put_oi / total_call_oi if total_call_oi > 0 else 0.0

        return {
            'total_call_oi': total_call_oi,
            'total_put_oi': total_put_oi,
            'pcr': pcr,
        }

    def _calc_shift_conviction(self,
                          prev_snapshot: pd.DataFrame,
                          curr_snapshot: pd.DataFrame,
                          prev_ratios: Optional[Dict],
                          curr_ratios: Dict,
                          curr_timestamp: str,
                          underlying_symbol: str,
                          expiry: str) -> Dict:
        """
        Shift tracking — the conviction architecture, per side, then combined.

        Returns each side's conviction (the signed streak), streak and
        days-since-shift, plus `combined_conviction` — the NET streak. Nothing else: the ranking score —
        conviction × urgency × freshness — was deleted on 2026-11-14 together with
        both multipliers. Time is stored as a measurement (`days_to_expiry`,
        `{side}_days_since_shift`) and weights nothing.
        """
        shift_scores = {}

        # Spot at THIS snapshot. Recorded on any thesis opened here, so the
        # alerter can later tell a completed move from a wall that was already
        # behind price before the story existed.
        try:
            spot = float(curr_snapshot['underlying_price'].iloc[0])
        except (KeyError, IndexError, TypeError, ValueError):
            spot = None

        call_shift_data = self._process_shift_for_side(
            prev_ratios, curr_ratios, 'call',
            curr_timestamp, underlying_symbol, expiry, spot
        )
        shift_scores.update(call_shift_data)

        put_shift_data = self._process_shift_for_side(
            prev_ratios, curr_ratios, 'put',
            curr_timestamp, underlying_symbol, expiry, spot
        )
        shift_scores.update(put_shift_data)

        # Combined conviction — the one summary of direction. A side with no
        # thesis contributes 0.0 (not None), so a one-sided view reads as half
        # its side's conviction. See analytics.conviction.combine.
        call_conviction = call_shift_data.get('call_conviction', 0.0) or 0.0
        put_conviction  = put_shift_data.get('put_conviction', 0.0) or 0.0
        shift_scores['combined_conviction'] = analytics_conviction.combine(
            call_conviction, put_conviction)

        return shift_scores

    def _process_shift_for_side(self,
                                prev_ratios: Optional[Dict],
                                curr_ratios: Dict,
                                side: str,
                                curr_timestamp: str,
                                underlying_symbol: str,
                                expiry: str,
                                spot: float = None) -> Dict:
        """
        Shift detection and conviction scoring for one side (call or put).

        Thesis state lives in theses.db, not a per-side JSON dict. The
        conviction maths is unchanged; only where the streak and direction are
        read from and written to has moved.
        """
        prefix = f"{side}_"

        # INVARIANT: only an OPEN thesis may produce conviction. A closed one is
        # a story that already finished — deriving conviction from it would keep
        # reporting a confident direction on a move that is over.
        #
        # Looked up BEFORE the prev_ratios guard below, because that guard needs it.
        thesis = thesis_store.get_open_thesis(underlying_symbol, expiry, side,
                                              db_path=self.theses_db)

        # A pair that cannot be COMPARED detects no shift. That does NOT mean the
        # side has no thesis — a thesis is a long-lived story opened by some
        # earlier shift, and it is still open. _carry_forward_shift is the branch
        # for both cases below: it means "no shift this snapshot, but a thesis
        # exists", and it returns the no-thesis values (conviction 0, streak 0,
        # days-since-shift NULL) only when there genuinely is no thesis.
        #
        # Case 1 — no previous ratios. Reachable only when the PREVIOUS snapshot
        # is in options_data but its oi_ratios row is missing — i.e. after a
        # `success_no_ratios` collection (see engine._calculate_and_store_oi_ratios).
        # Never yet observed. This used to return _get_no_shift_scores, whose
        # meaning is "there is no thesis on this side" — a different claim from
        # "I could not compare" — so the scorer reported no view while a live one
        # existed, the same species of error as writing a row with NULL walls.
        if not prev_ratios:
            return self._carry_forward_shift(prefix, thesis, curr_timestamp)

        prev_highest = prev_ratios[f'{side}_highest_strike']
        curr_highest = curr_ratios[f'{side}_highest_strike']
        prev_second  = prev_ratios[f'{side}_second_highest_strike']

        # Case 2 — a wall of 0.0 on THIS side, in either snapshot (2026-11-26).
        # oi_marking stores a missing wall as strike 0.0: the download carried no
        # contracts of this type in the ATM window, or the marking step failed and
        # marked nothing. Such a snapshot has no wall on this side to compare.
        # Compared anyway, 0.0 -> 56800 reads as a move HIGHER: run through the
        # real engine and scorer, a put-less snapshot followed by a complete one
        # opened a put thesis where nothing had moved, and reversed a live LOWER
        # thesis into HIGHER. process_live_snapshot checks only the NEWEST
        # snapshot for completeness, so the PREVIOUS one can arrive here with a
        # 0.0 wall; the current one can only through calculate_all_scores, which
        # checks neither. Per side: the other side's walls are compared as normal.
        #
        # Accepted cost: a REAL wall move across such a snapshot is not counted —
        # the next pair compares the new wall with itself. Comparing against the
        # last snapshot with a real wall instead was rejected: the engine's tie
        # hint (engine._fetch_prior_leaders) also reads the 0.0 after the gap, so
        # an exact OI tie would then go to the lower strike and read as a move
        # nothing traded. Under this rule that tie switch is not counted as a
        # move; the row (and so the alerter's level) names the lower tied strike.
        if prev_highest == 0.0 or curr_highest == 0.0:
            return self._carry_forward_shift(prefix, thesis, curr_timestamp)

        shift_occurred = (curr_highest != prev_highest)

        if not shift_occurred:
            return self._carry_forward_shift(prefix, thesis, curr_timestamp)

        # --- Shift detected ---

        # P2: direction
        shift_direction = analytics_conviction.HIGHER if curr_highest > prev_highest \
            else analytics_conviction.LOWER

        # P3/P4: magnitude and type kept as metadata on the shift record
        if underlying_symbol not in self.asset_metadata:
            raise ValueError(
                f"No metadata found for {underlying_symbol}. "
                f"Populate assets/assets_select.csv with strike_size for this asset."
            )
        strike_interval_size = self.asset_metadata[underlying_symbol]['strike_interval']
        intervals  = max(1, int(abs(curr_highest - prev_highest) / strike_interval_size))
        shift_type = "PROMOTION" if curr_highest == prev_second else "OUTSIDER"

        # P8: streak update — open / strengthen / reverse
        if thesis is None:
            # No live story: this shift starts one.
            thesis_id = thesis_store.open_thesis(
                underlying_symbol, expiry, side, shift_direction, curr_timestamp,
                db_path=self.theses_db, spot_at_open=spot)
            streak = 1
        elif thesis['direction'] == shift_direction:
            # Same direction: the existing story strengthens.
            streak = thesis['streak'] + 1
            thesis_id = thesis['id']
            thesis_store.strengthen(thesis_id, streak, curr_timestamp,
                                    db_path=self.theses_db)
        else:
            # Opposite direction: this story is invalidated before its move
            # played out. Closing it and opening the replacement is ONE
            # transaction — a crash between the two would leave this side with
            # no thesis at all, reading as silent zero conviction.
            thesis_id = thesis_store.reverse_thesis(
                underlying_symbol, expiry, side, thesis['id'],
                shift_direction, curr_timestamp,
                db_path=self.theses_db, spot_at_open=spot)
            streak = 1

        # Conviction — owned by analytics.conviction, the single definition:
        # the streak with the direction's sign.
        conviction = analytics_conviction.conviction(shift_direction, streak)

        # Append the wall-move fact. Never updated; kept as long as its thesis
        # is — a closed thesis older than 90 trading days goes, with its shifts,
        # at end of day.
        thesis_store.record_shift(
            thesis_id=thesis_id,
            timestamp=curr_timestamp,
            old_strike=float(prev_highest),
            new_strike=float(curr_highest),
            direction=shift_direction,
            magnitude=intervals,
            shift_type=shift_type,
            streak_at_event=streak,
            db_path=self.theses_db,
        )

        return {
            f'{prefix}conviction':        conviction,
            f'{prefix}streak':            streak,
            f'{prefix}days_since_shift':  0,     # the shift is in THIS snapshot
        }

    def _carry_forward_shift(self,
                            prefix: str,
                            thesis,
                            curr_timestamp: str) -> Dict:
        """
        Carry conviction forward between shifts, from the OPEN thesis.

        No open thesis means no view at all — conviction 0 and days-since-shift
        NULL, which is what makes the dashboard show a blank Since and Inactive
        status after a thesis completes or is invalidated.

        `days_since_shift` is an integer count of trading days from the day of
        the side's last shift (exclusive) to today (inclusive): 0 on the shift
        day, 1 on the next trading day. A measurement, stored as such — the
        freshness curve that used to turn it into a weight is gone (2026-11-14).
        """
        if thesis is None:
            return self._get_no_shift_scores(prefix)

        streak = thesis['streak']
        conviction = analytics_conviction.conviction(thesis['direction'], streak)

        days_since_shift = temporal.count_trading_days(
            date.fromisoformat(str(thesis['last_shift_at'])[:10]),
            date.fromisoformat(str(curr_timestamp)[:10]),
            _HOLIDAYS)

        return {
            f'{prefix}conviction':        conviction,
            f'{prefix}streak':            streak,
            f'{prefix}days_since_shift':  days_since_shift,
        }

    def _get_no_shift_scores(self, prefix: str) -> Dict:
        """Return zero conviction when no shift has ever fired for this side."""
        return {
            f'{prefix}conviction':        0.0,
            f'{prefix}streak':            0,
            f'{prefix}days_since_shift':  None,   # NULL — no active thesis
        }

    # ============================================================================
    # HELPER METHODS
    # ============================================================================

    def _store_scores(self, scores_dict: Dict):
        """Store calculated scores in scores database"""
        try:
            with self._get_scores_connection() as conn:
                cols = ', '.join(scores_dict.keys())
                placeholders = ', '.join(['?'] * len(scores_dict))
                conn.execute(
                    f"INSERT OR IGNORE INTO component_scores ({cols}) VALUES ({placeholders})",
                    list(scores_dict.values())
                )
                conn.commit()
                logger.debug(f"Stored scores for {scores_dict['timestamp']}")

        except sqlite3.IntegrityError as e:
            if "UNIQUE constraint failed" in str(e):
                logger.error(f"DUPLICATE score rejected: {scores_dict['underlying_symbol']} "
                             f"{scores_dict['expiry']} {scores_dict['timestamp']} — same snapshot processed twice")
                raise
        except Exception as e:
            logger.error(f"Error storing scores: {e}")
            raise


# ============================================================================
# MAIN EXECUTION
# ============================================================================

if __name__ == "__main__":
    # Entry-point logging config. Lives HERE, not at module level, so importing
    # this module never pre-empts the importing daemon's own configuration.
    logging.basicConfig(level=logging.INFO)

    # Example usage
    calc = ComponentCalculator(
        source_db="data/options_database.db",
        scores_db="data/component_scores.db"
    )

    # Calculate scores for test asset
    calc.calculate_all_scores(
        underlying_symbol="asset_13_IDX_I",
        expiry="2025-10-07"
    )

    print("Component calculation complete!")
