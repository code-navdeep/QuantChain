"""
Enhanced Dhan Options Data Provider
Clean architecture with standardized schema and efficient data flow
"""

import sqlite3
import pandas as pd
import logging
import time
import signal
import sys
from datetime import datetime, timedelta
import os
import requests
import json
import zmq
from contextlib import contextmanager
from typing import Optional, Dict, List, Tuple
from store import db
from market.scheduler import ScheduleManager
from config.asset_config import get_all_assets, get_asset, underlying_symbol
from analytics import temporal
# The ATM-window import moved with the code that used it: market/oi_marking.py
# owns `from market.strikes import atm_window_strikes`. engine.py takes no part in that
# arithmetic, and the window is shared between exactly two consumers that must
# agree — the OI marking and the archive extractor — so a stale third importer
# here would misstate which.
#
# Module, not names — the OI marking pipeline. Qualified calls keep the origin of
# each step visible inside collect_asset, which is long.
from market import oi_marking
# The sweep-role vocabulary the snapshot_ready message carries. Defined by its
# consumer, calc/cycle_buffer.py, which is the code that decides what a 'front'
# arrival means; imported here so the two sides cannot spell it differently.
from calc.cycle_buffer import SWEEP_FULL, SWEEP_FRONT

# The heartbeat path lives in heartbeat.py, with the dashboard's reader. It was
# spelled out here AND in dashboard.py, so changing one greyed the health dot for
# a service that was running perfectly.
from services import heartbeat
from services import bootstrap
from services.pacer import RequestPacer

# NOTE: there is deliberately no sys.path manipulation here any more. It existed
# so three bare-name imports of scripts/ modules would resolve; all three are
# package-style imports in eod/eod.py now, and eod/ is a regular package that
# needs no path setup. See the warning block in eod/eod.py.

# .env + data/logs + logging, in the one order that works — see services/bootstrap.py.
# override_env=True is this service's existing behaviour (load_dotenv(override=True)),
# stated explicitly because ohlc_engine and oi_daemon deliberately do NOT override.
bootstrap.configure('engine.log', override_env=True)
logger = logging.getLogger(__name__)

# EOD orchestration lives in eod/eod.py. It owns the optional-import guards for
# historical_extractor and backfill_signals, so this file carries no copy of that
# try/except-and-flag pattern — including for the startup historical.db call,
# which uses the same guard via eod.ensure_historical_schema().
#
# ⚠ THE SUBMODULE, NOT THE PACKAGE. A bare `import eod` binds eod/__init__.py,
# which is docstring-only, so ensure_historical_schema() below would raise
# AttributeError at startup — and the import itself would succeed, putting the
# failure somewhere else entirely.
#
# ⚠ Imported AFTER the bootstrap call above: eod/eod.py logs a warning at import
# if either optional module is missing, and that warning must reach the handlers.
from eod import eod


# There is no AssetConfig here any more. It was a six-field dataclass describing
# an asset, which is what asset_config.AssetInfo already is — built once at
# import from a CSV that has been validated, against a registry that RAISES on a
# bad row. Two dataclasses for one asset means two places to add a field and one
# of them silently missing it.
#
# Everything this file reads off an asset — asset_name, asset_id, segment_code,
# number_expiries — is on AssetInfo. The old subset also declared lot_size and
# exchange and read NEITHER: get_expiry_list uses `info.exchange` from
# get_asset(), which was already an AssetInfo.


# ---------------------------------------------------------------------------
# THE SWEEP SCHEDULE — the front expiry all day, one full cycle after the close.
#
# Decided 2026-11-16, after measuring Dhan's pacing (see services/pacer.py). The
# option-chain endpoint allows TEN requests per rolling window of ~65 s for the whole
# account — the 11th is refused, at ANY spacing above the 3 s per-combination rule.
# At the 3.5 s floor .env sets, with the pacer's back-off absorbing one refusal per
# cycle, ~11.4 requests a minute are accepted, so 84 front expiries take ~7.4 minutes
# — two snapshots in every 15-minute block — and that is the whole intraday budget.
# The front expiry is
# where the walls, the theses, the alerts and GEX (front-month only since the same
# day) come from. The back expiries feed exactly one
# computation, the constant-maturity IV, which takes ONE observation per asset per
# day — so they are fetched ONCE a day, after the window closes, by
# collect_full_cycle, inside the end-of-day sequence. Dhan serves the complete
# snapshot after 15:30 (user, stated fact).
#
# So an intraday sweep fetches the FRONT expiry of every asset and nothing else. The
# ROLE a snapshot message carries follows the COUNT: an asset configured for one
# expiry is 'full' on every sweep, because one expiry is its whole cycle and the IV
# layer must not skip it. The IV layer acts only on 'full' arrivals
# (calc/cycle_buffer.py); GEX computes on every front arrival; the scorer takes
# every message.
#
# Until 2026-11-16 (for a few hours) the back expiries came round for a rotating
# third of the assets every sweep and for all of them from 15:00. At the measured
# ceiling that sweep was ~12 minutes — one snapshot per block, not two.
# ---------------------------------------------------------------------------

def sweep_plan(assets: list) -> list:
    """
    The plan for one intraday sweep: [(asset, expiries_to_fetch, role)] in CSV
    order. Every asset fetches ONE expiry — its front — with role SWEEP_FRONT,
    except an asset configured for exactly one expiry, whose one expiry is its
    whole cycle and which is therefore SWEEP_FULL.
    """
    plan = []
    for asset in assets:
        role = SWEEP_FULL if asset.number_expiries == 1 else SWEEP_FRONT
        plan.append((asset, 1, role))
    return plan


def collect_full_cycle(engine, assets: list) -> Tuple[int, int]:
    """
    The once-a-day full cycle: every configured expiry of every asset, role
    SWEEP_FULL, in CSV order. 252 requests for the current roster — about 22
    minutes at the 3.5 s floor `.env` sets. Run by run_close_of_day ONCE per
    trading day, after the collection window has closed, immediately before
    eod.run_eod_tasks, so the IV layer's daily observation (the post-close row)
    and the archive's day-end rows both come from it.

    Returns (succeeded, failed). Stops early on shutdown, like the sweep loop.
    """
    succeeded = failed = 0
    logger.info(f"Post-close full cycle: {len(assets)} assets, every configured expiry")
    for asset in assets:
        if not running:
            logger.info("Shutdown requested — stopping the full cycle")
            break
        logger.info(
            f"Collecting: {asset.asset_name} "
            f"(ID: {asset.asset_id}, {SWEEP_FULL}, expiries: {asset.number_expiries})")
        try:
            if engine.collect_asset(asset.asset_id, asset.segment_code,
                                    asset.number_expiries, SWEEP_FULL):
                succeeded += 1
            else:
                failed += 1
                logger.warning(f"Failed to collect {asset.asset_name}")
        except Exception as e:
            failed += 1
            logger.error(f"Error collecting {asset.asset_name}: {e}")
    logger.info(f"Post-close full cycle completed: {succeeded} success, {failed} failed")
    return succeeded, failed


def close_of_day_due(schedule_manager, now=None, marker_path=None) -> bool:
    """
    Is the close-of-day run due RIGHT NOW? Two conditions, both required: today's
    collection window has closed (the scheduler's question) and today has not yet
    been claimed in the on-disk marker (eod.close_of_day_claimed — the once-a-day
    question). Once per trading day, whatever restarts or rebuilds happen in
    between: the marker is a file under data/, not process memory.

    ⚠ The memory WAS a local variable inside main() until 2026-11-16, reset on
    every start — so a restart after the close ran the whole sequence again. That
    was a design error, never a decision. The user's rule: the sequence runs ONLY
    as the one EOD run after that day's close.
    """
    now = datetime.now() if now is None else now
    return (schedule_manager.window_closed_today(now)
            and not eod.close_of_day_claimed(now.date(), marker_path))


def run_close_of_day(engine, assets: list, today, marker_path=None) -> bool:
    """
    The one close-of-day run: CLAIM the day on disk first, then the post-close
    full cycle, then the end-of-day tasks that read its rows.

    The claim comes before the first request, so a run that crashes or is
    interrupted is NOT retried that day — the log says so, and any replay is the
    operator's by hand. A claim that did not stick means the run does not start
    (eod.claim_close_of_day has already logged why). Returns whether it started.
    """
    if not eod.claim_close_of_day(today, marker_path):
        return False
    marker = eod.CLOSE_OF_DAY_MARKER if marker_path is None else marker_path
    logger.info(f"Collection window closed — close-of-day run claimed for {today} in "
                f"{marker}; post-close full cycle, then EOD tasks")
    collect_full_cycle(engine, assets)
    if running:
        eod.run_eod_tasks(target_date=today)
    else:
        logger.warning(f"Shutdown during the post-close cycle: the EOD tasks did not run "
                       f"for {today} and will NOT be retried today — the day is claimed")
    return True


class PersonalDhanClient:
    """Enhanced Dhan client with clean architecture and efficient data storage."""
    
    def __init__(self, client_id: str = None, access_token: str = None, db_path: str = None):
        # Load from environment variables if not provided
        self.client_id = client_id or os.getenv('DHAN_CLIENT_ID')
        self.access_token = access_token or os.getenv('DHAN_ACCESS_TOKEN')
        self.base_url = os.getenv('DHAN_BASE_URL', 'https://api.dhan.co/v2')
        
        if not self.client_id or not self.access_token:
            raise ValueError("Dhan client_id and access_token must be provided or set in environment variables")
        
        # Database path configuration
        if db_path:
            self.db_path = db_path
        elif os.getenv('DB_PATH'):
            self.db_path = os.getenv('DB_PATH')
        else:
            # Relative to the working directory, never __file__. Derived from
            # __file__ this would become
            # services/data/options_database.db, os.makedirs would CREATE it, and
            # the engine would collect into a database inside the image while every
            # reader looked at the bind-mounted one. Silent: collection succeeds.
            data_dir = "data"
            os.makedirs(data_dir, exist_ok=True)
            self.db_path = os.path.join(data_dir, "options_database.db")
        
        # Pacing: ONE fixed floor between any two requests, measured from the previous
        # request's completion. The code default is Dhan's documented 3 s; .env sets
        # 3.5 s, and the refusals Dhan's count throttle produces are absorbed by the
        # pacer's back-off — accepted as the pacing mechanism (user, 2026-11-16). See
        # services/pacer.py for the 2026-11-16 measurements and the defect it replaces.
        self.pacer = RequestPacer(float(os.getenv('BASE_RATE_LIMIT_DELAY', '3.0')))
        self.max_retries = int(os.getenv('MAX_RETRIES', '3'))
        self._api_timeout = float(os.getenv('API_TIMEOUT', '30'))
        
        self._init_database()
        logger.info(f"Enhanced Dhan provider initialized with database at {self.db_path}")

        # Initialize ZMQ publisher for snapshot notifications
        zmq_bind_address = os.getenv("ZMQ_BIND_ADDRESS", "tcp://0.0.0.0:5555")
        self.zmq_context = zmq.Context()
        self.zmq_publisher = self.zmq_context.socket(zmq.PUB)
        self.zmq_publisher.bind(zmq_bind_address)
        logger.info(f"ZMQ publisher initialized on {zmq_bind_address}")
    
    @contextmanager
    def get_db_connection(self):
        """
        Read-write connection to options_database.db, with this engine's own
        tuning. db.py owns the base settings; foreign_keys and cache_size are
        engine-specific and are passed through rather than normalised away.
        """
        with db.read_write(
            self.db_path,
            timeout=float(os.getenv('DB_TIMEOUT', '30.0')),
            pragmas={
                'foreign_keys': 'ON',
                'cache_size': int(os.getenv('DB_CACHE_SIZE', '-64000')),
            },
        ) as conn:
            yield conn

    def _init_database(self):
        """Initialize database with clean standardized schema - all tables in single execution"""
        with self.get_db_connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            # Execute complete database schema creation in single statement
            conn.executescript('''
                -- Core Business Tables
                CREATE TABLE IF NOT EXISTS options_data (
                    timestamp TIMESTAMP NOT NULL,
                    symbol TEXT NOT NULL,
                    strike REAL NOT NULL,
                    option_type TEXT NOT NULL CHECK (option_type IN ('CE', 'PE')),
                    expiry TEXT NOT NULL,
                    last_price REAL DEFAULT 0,
                    bid_price REAL DEFAULT 0,
                    ask_price REAL DEFAULT 0,
                    volume INTEGER DEFAULT 0,
                    oi INTEGER DEFAULT 0,
                    -- previous_oi is the PREVIOUS TRADING DAY'S closing OI, taken
                    -- verbatim from the Dhan API and constant all day for a
                    -- contract. daily_oi_change is therefore a day-over-day
                    -- CUMULATIVE LEVEL, not a rate: it grows through the session
                    -- because its anchor is fixed behind it.
                    --
                    -- Named `oi_change` until 2026-08-10, which collided with the
                    -- snapshot-over-snapshot quantity oi.py built under the same
                    -- name. That collision hid a mismatch in 12 z-scores, which
                    -- compared a minutes-long change against a session-long
                    -- baseline.
                    previous_oi INTEGER DEFAULT 0,
                    daily_oi_change INTEGER DEFAULT 0,
                    iv REAL DEFAULT 0,
                    delta REAL DEFAULT 0,
                    gamma REAL DEFAULT 0,
                    theta REAL DEFAULT 0,
                    vega REAL DEFAULT 0,
                    underlying_price REAL DEFAULT 0,
                    underlying_symbol TEXT NOT NULL,
                    provider TEXT DEFAULT 'dhan',
                    is_highest_call_oi BOOLEAN DEFAULT FALSE,
                    is_second_highest_call_oi BOOLEAN DEFAULT FALSE,
                    is_highest_put_oi BOOLEAN DEFAULT FALSE,
                    is_second_highest_put_oi BOOLEAN DEFAULT FALSE,
                    is_highest_call_oi_change BOOLEAN DEFAULT FALSE,
                    is_highest_put_oi_change BOOLEAN DEFAULT FALSE,
                    UNIQUE(underlying_symbol, strike, option_type, expiry, timestamp),
                    UNIQUE(symbol, timestamp)
                );

                -- Analysis Tables
                CREATE TABLE IF NOT EXISTS oi_ratios (
                    timestamp TIMESTAMP NOT NULL,
                    underlying_symbol TEXT NOT NULL,
                    expiry TEXT NOT NULL,
                    call_highest_oi INTEGER DEFAULT 0,
                    call_second_highest_oi INTEGER DEFAULT 0,
                    call_ratio REAL DEFAULT 0.0,
                    put_highest_oi INTEGER DEFAULT 0,
                    put_second_highest_oi INTEGER DEFAULT 0,
                    put_ratio REAL DEFAULT 0.0,
                    call_highest_strike REAL DEFAULT 0,
                    call_second_highest_strike REAL DEFAULT 0,
                    put_highest_strike REAL DEFAULT 0,
                    put_second_highest_strike REAL DEFAULT 0,
                    -- 1 when another window strike shares the leader's OI, so
                    -- the wall was decided by the incumbency rule (2026-11-14)
                    call_wall_tied INTEGER DEFAULT 0,
                    put_wall_tied INTEGER DEFAULT 0,
                    PRIMARY KEY (underlying_symbol, expiry, timestamp)
                );

                -- System Tables
                CREATE TABLE IF NOT EXISTS collection_status (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    underlying_symbol TEXT NOT NULL,
                    timestamp TIMESTAMP,
                    status TEXT NOT NULL,
                    error_message TEXT,
                    records_collected INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS expiry_cache (
                    asset_id INTEGER NOT NULL,
                    segment_code TEXT NOT NULL,
                    expiry_dates TEXT NOT NULL,
                    cached_timestamp TIMESTAMP NOT NULL,
                    cache_expires_at TIMESTAMP NOT NULL,
                    PRIMARY KEY (asset_id, segment_code)
                );

                -- Optimized Indexes
                CREATE INDEX IF NOT EXISTS idx_options_symbol_timestamp 
                ON options_data(underlying_symbol, timestamp DESC);

                CREATE INDEX IF NOT EXISTS idx_options_expiry_strike 
                ON options_data(underlying_symbol, expiry, strike, option_type);

                CREATE INDEX IF NOT EXISTS idx_collection_status_symbol_time
                ON collection_status(underlying_symbol, timestamp DESC);

                CREATE INDEX IF NOT EXISTS idx_oi_ratios_symbol_timestamp 
                ON oi_ratios(underlying_symbol, timestamp DESC);
            ''')
            
            logger.info("Complete database schema initialized with all tables and indexes")
    
    # load_assets is gone — main() calls asset_config.get_all_assets() directly.
    #
    # It re-derived AssetInfo from the raw frame row by row, and carried a
    # try/except coercing number_expiries with a fallback to 1. That branch was
    # DEAD: asset_config validates the field to 1..MAX_NUMBER_EXPIRIES and RAISES
    # at import, so an invalid value never reaches here.
    #
    # ⚠ AND THE FALLBACK WAS WORSE THAN THE RAISE IT COULD NOT REACH. An asset
    # silently collecting one expiry instead of three starves its GEX/IV cycle
    # buffer permanently — the buffer waits for a count that never arrives — which
    # is the failure that cost Nifty 97 hours and Sensex 190.

    def collect_asset(self, asset_id: int, segment_code: str, num_expiries: int,
                      sweep_role: str) -> bool:
        """
        Collect one asset's option chains for this sweep — `num_expiries` of its live
        expiries, front first — store them in one transaction, and publish one
        snapshot_ready per stored expiry.

        `sweep_role` is SWEEP_FULL or SWEEP_FRONT — SWEEP_FRONT from sweep_plan's
        intraday sweeps, SWEEP_FULL from collect_full_cycle after the close — and
        rides on every message this call publishes so the IV layer can tell a
        front-only arrival from one that belongs to a whole cycle.
        """
        try:
            logger.info(f"Collecting data for asset {asset_id} in segment {segment_code}")
            
            # Get expiry list first
            expiry_list = self.get_expiry_list(asset_id, segment_code)
            if not expiry_list:
                self._log_collection_status(underlying_symbol(asset_id, segment_code), 'failed', 'No expiry dates available', 0)
                return False
            
            # Collect data for specified number of expiries
            expiries_to_collect = expiry_list[:num_expiries]
            all_dfs = []
            
            for expiry in expiries_to_collect:
                df = self.get_option_chain(expiry, asset_id, segment_code)
                if not df.empty:
                    all_dfs.append(df)
            
            if not all_dfs:
                self._log_collection_status(underlying_symbol(asset_id, segment_code), 'no_data', 'No option chain data collected', 0)
                return False
            
            # Combine all DataFrames
            df = pd.concat(all_dfs, ignore_index=True)

            # One transaction, but NOT atomic in effect — and that is deliberate.
            #
            # _calculate_and_store_oi_ratios never raises: a failure there must not
            # cost us the option chain, because options_data is the irreplaceable
            # raw record (the moment cannot be re-fetched) while oi_ratios is fully
            # derivable from it. So a ratio failure is swallowed and execution falls
            # through to the commit below — committing options_data WITHOUT its
            # matching oi_ratios row.
            #
            # That is exactly what the scorer later meets as "No OI ratios found",
            # where it now skips the snapshot rather than writing a partial row.
            # Because the shortfall is otherwise invisible outside a log line, it is
            # recorded in collection_status so it can be QUERIED, not grepped.
            with self.get_db_connection() as conn:
                # ========================================
                # OI PROCESSING SYSTEM INTEGRATION POINT
                # Calculate OI markings on the ATM±20 (40-strike) window then merge
                # back to the full dataset. INSIDE the connection since 2026-11-14:
                # the marker needs the PREVIOUS snapshot's walls — the incumbency
                # hint for an exact OI tie — read from oi_ratios before this
                # snapshot's own row is written below.
                # ========================================
                prior_leaders = self._fetch_prior_leaders(
                    underlying_symbol(asset_id, segment_code), conn)

                oi_df = oi_marking.filter_strikes_for_oi_processing(df, strike_range=20)

                # Process OI markings on the filtered, meaningful strikes only.
                oi_df = oi_marking.mark_oi_leaders_on_filtered_data(oi_df, prior_leaders)

                # Merge OI markings back to the complete dataset. Strikes outside
                # the ATM±20 window get False markings; strikes inside get the
                # calculated markings.
                df = oi_marking.merge_oi_results_back_to_full_dataset(df, oi_df)

                try:
                    # Store DataFrame directly - matches database schema exactly
                    df.to_sql('options_data', conn, if_exists='append', index=False, method='multi')
                    records_stored = len(df)
                except sqlite3.IntegrityError as e:
                    logger.warning(f"Constraint violation during insertion: {e}")
                    records_stored = 0

                # Calculate and store OI ratios in the same transaction as options_data
                ratios_stored = self._calculate_and_store_oi_ratios(oi_df, conn=conn)

                # Log collection status. A snapshot whose chain landed but whose
                # ratios did not is NOT a plain success — say so, rather than
                # recording a green row over a half-written snapshot.
                if ratios_stored:
                    status, error_message = 'success', None
                else:
                    status = 'success_no_ratios'
                    error_message = ('options_data written without matching oi_ratios row; '
                                     'this snapshot cannot be scored')
                    logger.warning(
                        f"OI RATIOS: {underlying_symbol(asset_id, segment_code)} snapshot "
                        f"committed WITHOUT ratios — scorer will skip it"
                    )

                conn.execute('''
                    INSERT INTO collection_status (underlying_symbol, timestamp, status, error_message, records_collected)
                    VALUES (?, ?, ?, ?, ?)
                ''', (underlying_symbol(asset_id, segment_code), datetime.now().isoformat(),
                      status, error_message, records_stored))

                conn.commit()

            # Publish ZMQ event for each unique (underlying_symbol, expiry, timestamp) combination
            if records_stored > 0:
                # Extract unique combinations from the stored DataFrame
                unique_snapshots = df[['underlying_symbol', 'expiry', 'timestamp']].drop_duplicates()

                # How many expiries this call ACTUALLY delivered. The CSV's
                # number_expiries is an intent; GEX and IV used to read it as a
                # guarantee, so a single uncollectable expiry left their cycle
                # buffer one arrival short — for ever, since the next round's
                # re-arrival evicts and restarts it. nunique() on the column,
                # not len(unique_snapshots): each expiry is fetched a moment
                # apart, so the rows differ by timestamp too.
                #
                # `sweep` says what KIND of sweep this is for the asset: 'full'
                # (every configured expiry was asked for — the count is then the
                # cycle's delivery) or 'front' (only the front expiry — the IV
                # layer ignores the message; GEX computes on it). The count keeps
                # its meaning on both.
                expiries_in_cycle = int(unique_snapshots['expiry'].nunique())

                for _, row in unique_snapshots.iterrows():
                    event_message = json.dumps({
                        'event': 'snapshot_ready',
                        'underlying_symbol': row['underlying_symbol'],
                        'expiry': row['expiry'],
                        'timestamp': row['timestamp'],
                        'expiries_in_cycle': expiries_in_cycle,
                        'sweep': sweep_role
                    })
                    self.zmq_publisher.send_string(event_message)
                    logger.debug(f"ZMQ: Published snapshot_ready for {row['underlying_symbol']} expiry {row['expiry']}")

                logger.info(f"Published {len(unique_snapshots)} ZMQ snapshot_ready events")

            logger.info(f"Successfully collected and stored {records_stored} records for asset {asset_id}")

            # Heartbeat for the dashboard's aliveness dot. Never raises — see
            # heartbeat.touch.
            heartbeat.touch(heartbeat.OI)

            return True
            
        except Exception as e:
            logger.error(f"Error collecting asset {asset_id}: {e}")
            self._log_collection_status(underlying_symbol(asset_id, segment_code), 'failed', str(e), 0)
            return False

    def _log_collection_status(self, symbol: str, status: str, error_message: str = None, records_count: int = 0):
        """
        Internal method to log collection status.

        The parameter is `symbol`, NOT `underlying_symbol`. This module imports
        `asset_config.underlying_symbol` — the function that BUILDS the
        `asset_{id}_{segment}` identity — and a parameter of that name rebinds it
        to a plain string for this whole body, so any call to it here would fail.
        Nothing calls it today; the name is corrected because this is the exact
        shadowing class that already forced `analytics.temporal` to be imported as
        a module, and that hid an `INDEX_NAMES` rebinding in `dashboard.py`.
        """
        try:
            with self.get_db_connection() as conn:
                conn.execute('''
                    INSERT INTO collection_status (underlying_symbol, timestamp, status, error_message, records_collected)
                    VALUES (?, ?, ?, ?, ?)
                ''', (symbol, datetime.now().isoformat(), status,
                      error_message, records_count))
                conn.commit()
        except Exception as e:
            logger.error(f"Error logging collection status: {e}")
    
    def _make_api_request(self, endpoint: str, payload: Dict, retries: int = None) -> Optional[Dict]:
        """POST to Dhan, paced by self.pacer; retries a 429, a transport error or a
        non-200 up to `retries` more times.

        EVERY attempt — the first and each retry — goes through pacer.wait() first,
        and EVERY attempt stamps pacer.completed() whether it returned or raised.
        That is what makes a retry of the same (instrument, expiry) legal: Dhan
        refuses the same combination within 3 s, and the fixed 2 s retry wait that
        used to stand here was a documented source of the engine log's refusals.
        No sleep happens anywhere but inside the pacer.
        """
        if retries is None:
            retries = self.max_retries

        headers = {
            'access-token': self.access_token,
            'client-id': self.client_id,
            'Content-Type': 'application/json'
        }
        url = f"{self.base_url}{endpoint}"

        for attempt in range(retries + 1):
            self.pacer.wait()
            logger.debug(f"API request attempt {attempt + 1}/{retries + 1}: {endpoint}")
            try:
                response = requests.post(url, headers=headers, json=payload,
                                         timeout=self._api_timeout)
            except requests.exceptions.RequestException as e:
                self.pacer.completed()
                logger.error(f"API request failed (attempt {attempt + 1}/{retries + 1}): {e}")
                if attempt < retries:
                    continue
                logger.error(f"API request failed after {retries + 1} attempts: {endpoint}")
                return None
            self.pacer.completed()

            if response.status_code == 429:
                self.pacer.refused()
                logger.warning(
                    f"Rate limit hit — inter-request gap now {self.pacer.gap:.1f}s "
                    f"(attempt {attempt + 1}/{retries + 1}): {endpoint}")
                if attempt < retries:
                    continue
                logger.error(f"Rate limit exceeded after {retries + 1} attempts: {endpoint}")
                return None

            if response.status_code != 200:
                logger.error(
                    f"API request failed with status {response.status_code} "
                    f"(attempt {attempt + 1}/{retries + 1}): {endpoint}")
                if attempt < retries:
                    continue
                return None

            self.pacer.succeeded()
            logger.debug(f"API request successful: {endpoint}")
            return response.json()

        return None
    
    def validate_input(self, underlying_scrip: int, underlying_seg: str, expiry: str) -> Tuple[bool, str]:
        """Validate input parameters"""
        if not isinstance(underlying_scrip, int) or underlying_scrip <= 0:
            return False, f"Invalid asset ID: {underlying_scrip}"
        
        valid_segments = ['IDX_I', 'NSE_EQ', 'MCX_COMM', 'CME', 'CRYPTO']
        if underlying_seg not in valid_segments:
            return False, f"Invalid segment: {underlying_seg}. Must be one of {valid_segments}"
        
        if expiry:
            try:
                expiry_date = datetime.strptime(expiry, '%Y-%m-%d')
                if expiry_date.date() < datetime.now().date():
                    return False, f"Expiry date {expiry} is in the past"
            except ValueError:
                return False, f"Invalid expiry date format: {expiry}. Use YYYY-MM-DD"
        
        return True, "Valid"
    
    def get_expiry_list(self, underlying_scrip: int, underlying_seg: str) -> List[str]:
        """
        The expiries this asset will be collected for — LIVE ones only.

        A date that has already expired is never one of them, so it is dropped
        here rather than sent to the API to be refused. collect_asset then
        slices [:num_expiries] off a list that is entirely live, so it asks for
        N collectable expiries instead of N entries that may include dead ones.
        That is what refills the GEX/IV cycle buffer — silencing the
        "Expiry date ... is in the past" log line is the smaller half.

        ONE choke point on purpose: _cached_or_fetched_expiry_list has five
        return paths (cache hit, fresh fetch, stale-serve, and two empties), and
        filtering at each would be five places to drift apart.

        `>= today` as a string: ISO dates sort lexicographically, and keeping
        same-day matches validate_input's `< now.date()` test exactly — an
        expiry is still collectable on its own expiry day.
        """
        expiry_list = self._cached_or_fetched_expiry_list(underlying_scrip, underlying_seg)
        today = datetime.now().strftime('%Y-%m-%d')
        live = [e for e in expiry_list if e >= today]

        dropped = len(expiry_list) - len(live)
        if dropped:
            logger.warning(
                f"Expiry list for {underlying_scrip}/{underlying_seg}: dropped {dropped} "
                f"past expiry/expiries {[e for e in expiry_list if e < today]} — "
                f"{len(live)} live remain")
        return live

    def _cached_or_fetched_expiry_list(self, underlying_scrip: int, underlying_seg: str) -> List[str]:
        """Expiry dates as the cache or the API gives them — unfiltered."""
        if not isinstance(underlying_scrip, int) or underlying_scrip <= 0:
            logger.error(f"Invalid asset ID: {underlying_scrip}")
            return []
        
        valid_segments = ['IDX_I', 'NSE_EQ', 'MCX_COMM', 'CME', 'CRYPTO']
        if underlying_seg not in valid_segments:
            logger.error(f"Invalid segment: {underlying_seg}. Must be one of {valid_segments}")
            return []
        
        try:
            # Check cache first - see _expiry_cache_deadline for the rule
            with self.get_db_connection() as conn:
                cursor = conn.execute('''
                    SELECT expiry_dates, cache_expires_at 
                    FROM expiry_cache 
                    WHERE asset_id = ? AND segment_code = ?
                ''', (underlying_scrip, underlying_seg))
                
                cached_result = cursor.fetchone()
                
                if cached_result:
                    expiry_dates_json, cache_expires_at = cached_result
                    expires_at = datetime.fromisoformat(cache_expires_at)
                    
                    if datetime.now() < expires_at:
                        # Cache is valid, return cached data
                        expiry_list = json.loads(expiry_dates_json)
                        logger.debug(
                            f"Using cached expiry list for asset {underlying_scrip} "
                            f"(expires {cache_expires_at})")
                        return expiry_list
            
            # Cache miss or expired - fetch from API
            payload = {
                "UnderlyingScrip": underlying_scrip,
                "UnderlyingSeg": underlying_seg
            }
            
            response = self._make_api_request("/optionchain/expirylist", payload)

            if response and response.get('status') == 'success':
                expiry_list = response.get('data', [])
                logger.info(f"Retrieved {len(expiry_list)} expiry dates for asset {underlying_scrip}")
                
                # Serve until 00:00 the day after this asset's own cadence day.
                # An unknown asset yields exchange '' -> expiry_cadence_weekday
                # returns 1 (NSE), which is what every asset got before.
                info = get_asset(underlying_scrip, underlying_seg)
                cache_expires_at = self._expiry_cache_deadline(info.exchange if info else '')
                with self.get_db_connection() as conn:
                    conn.execute('''
                        INSERT OR REPLACE INTO expiry_cache 
                        (asset_id, segment_code, expiry_dates, cached_timestamp, cache_expires_at)
                        VALUES (?, ?, ?, ?, ?)
                    ''', (underlying_scrip, underlying_seg, json.dumps(expiry_list), 
                          datetime.now().isoformat(), cache_expires_at.isoformat()))
                    conn.commit()
                
                return expiry_list
            else:
                logger.error(f"API failed to get expiry list: {response}")
                
                # Extend existing cache on API failure - only until 00:00 tomorrow
                with self.get_db_connection() as conn:
                    cursor = conn.execute('''
                        SELECT expiry_dates FROM expiry_cache 
                        WHERE asset_id = ? AND segment_code = ?
                    ''', (underlying_scrip, underlying_seg))
                    
                    cached_result = cursor.fetchone()
                    
                    if cached_result:
                        # Retry tomorrow, NOT next cadence day — one refused
                        # request must not buy a full cycle of stale expiries.
                        new_expires_at = self._stale_cache_retry_deadline()
                        conn.execute('''
                            UPDATE expiry_cache 
                            SET cache_expires_at = ? 
                            WHERE asset_id = ? AND segment_code = ?
                        ''', (new_expires_at.isoformat(), underlying_scrip, underlying_seg))
                        conn.commit()
                        
                        expiry_list = json.loads(cached_result[0])
                        logger.warning(
                            f"API failed, serving stale expiry list for asset "
                            f"{underlying_scrip}/{underlying_seg} until {new_expires_at.isoformat()}")
                        return expiry_list
                
                return []
                
        except Exception as e:
            logger.error(f"Error getting expiry list: {e}")
            return []
    
    def fetch_option_chain(self, expiry: str, underlying_scrip: int, underlying_seg: str) -> Optional[Dict]:
        """Fetch raw option chain data from API"""
        is_valid, error_msg = self.validate_input(underlying_scrip, underlying_seg, expiry)
        if not is_valid:
            logger.error(
                f"Input validation failed for {underlying_scrip}/{underlying_seg} "
                f"expiry={expiry}: {error_msg}")
            return None
        
        try:
            payload = {
                "UnderlyingScrip": underlying_scrip,
                "UnderlyingSeg": underlying_seg,
                "Expiry": expiry
            }
            
            logger.info(f"Fetching option chain: Asset={underlying_scrip}, Segment={underlying_seg}, Expiry={expiry}")
            response = self._make_api_request("/optionchain", payload)
            
            if response and response.get('data'):
                logger.info(f"Successfully fetched option chain data for {underlying_scrip}")
                return response['data']
            else:
                logger.error(f"Failed to fetch option chain: {response}")
                return None
                
        except Exception as e:
            logger.error(f"Error fetching option chain: {e}")
            return None
    
    def parse_option_chain(self, option_chain_data: Dict, underlying_scrip: int, underlying_seg: str, expiry: str) -> pd.DataFrame:
        """Parse raw option chain data into standardized DataFrame"""
        if not option_chain_data:
            logger.warning("No option chain data to parse")
            return pd.DataFrame()
        
        # Validate expiry before processing
        if not expiry or expiry.strip() == "":
            logger.error("Cannot create valid symbols without expiry date")
            return pd.DataFrame()
        
        try:
            underlying_price = option_chain_data.get('last_price', 0)
            option_chain = option_chain_data.get('oc', {})
            
            if not option_chain:
                logger.warning("No option chain data in response")
                return pd.DataFrame()
            
            parsed_data = []
            timestamp = datetime.now().isoformat()
            sym = underlying_symbol(underlying_scrip, underlying_seg)
            
            for strike_str, strike_data in option_chain.items():
                try:
                    strike = float(strike_str)
                except (ValueError, TypeError):
                    logger.warning(f"Invalid strike price: {strike_str}")
                    continue
                
                # Process Call option
                if 'ce' in strike_data and strike_data['ce']:
                    ce_data = strike_data['ce']
                    greeks = ce_data.get('greeks', {})
                    
                    current_oi = ce_data.get('oi', 0) or 0
                    previous_oi = ce_data.get('previous_oi', 0) or 0
                    # Day-over-day: previous_oi is the prior session's CLOSING OI.
                    daily_oi_change = current_oi - previous_oi
                    
                    symbol = f"{sym}_CE_{strike}_{expiry}"
                    if any(char in symbol for char in [' ', '\t', '\n', '\r']):
                        logger.warning(f"Invalid symbol constructed: {symbol}")
                        continue
                    
                    parsed_data.append({
                        'timestamp': timestamp,
                        'symbol': symbol,
                        'strike': strike,
                        'option_type': 'CE',
                        'expiry': expiry,
                        'last_price': ce_data.get('last_price', 0) or 0,
                        'bid_price': ce_data.get('top_bid_price', 0) or 0,
                        'ask_price': ce_data.get('top_ask_price', 0) or 0,
                        'volume': ce_data.get('volume', 0) or 0,
                        'oi': current_oi,
                        'previous_oi': previous_oi,
                        'daily_oi_change': daily_oi_change,
                        'iv': ce_data.get('implied_volatility', 0) or 0,
                        'delta': greeks.get('delta', 0) or 0,
                        'gamma': greeks.get('gamma', 0) or 0,
                        'theta': greeks.get('theta', 0) or 0,
                        'vega': greeks.get('vega', 0) or 0,
                        'underlying_price': underlying_price,
                        'underlying_symbol': sym,
                        'provider': 'dhan'
                    })
                
                # Process Put option
                if 'pe' in strike_data and strike_data['pe']:
                    pe_data = strike_data['pe']
                    greeks = pe_data.get('greeks', {})
                    
                    current_oi = pe_data.get('oi', 0) or 0
                    previous_oi = pe_data.get('previous_oi', 0) or 0
                    # Day-over-day: previous_oi is the prior session's CLOSING OI.
                    daily_oi_change = current_oi - previous_oi
                    
                    symbol = f"{sym}_PE_{strike}_{expiry}"
                    if any(char in symbol for char in [' ', '\t', '\n', '\r']):
                        logger.warning(f"Invalid symbol constructed: {symbol}")
                        continue
                    
                    parsed_data.append({
                        'timestamp': timestamp,
                        'symbol': symbol,
                        'strike': strike,
                        'option_type': 'PE',
                        'expiry': expiry,
                        'last_price': pe_data.get('last_price', 0) or 0,
                        'bid_price': pe_data.get('top_bid_price', 0) or 0,
                        'ask_price': pe_data.get('top_ask_price', 0) or 0,
                        'volume': pe_data.get('volume', 0) or 0,
                        'oi': current_oi,
                        'previous_oi': previous_oi,
                        'daily_oi_change': daily_oi_change,
                        'iv': pe_data.get('implied_volatility', 0) or 0,
                        'delta': greeks.get('delta', 0) or 0,
                        'gamma': greeks.get('gamma', 0) or 0,
                        'theta': greeks.get('theta', 0) or 0,
                        'vega': greeks.get('vega', 0) or 0,
                        'underlying_price': underlying_price,
                        'underlying_symbol': sym,
                        'provider': 'dhan'
                    })
            
            if not parsed_data:
                logger.warning("No valid option data parsed")
                return pd.DataFrame()
            
            df = pd.DataFrame(parsed_data)
            logger.info(f"Parsed {len(df)} option records for asset {underlying_scrip}")
            
            return df
            
        except Exception as e:
            logger.error(f"Error parsing option chain: {e}")
            return pd.DataFrame()
    
    def get_option_chain(self, expiry: str, underlying_scrip: int, underlying_seg: str) -> pd.DataFrame:
        """Get standardized option chain DataFrame - expiry is required parameter"""
        try:
            # Fetch raw data with explicit expiry
            option_chain_data = self.fetch_option_chain(expiry, underlying_scrip, underlying_seg)
            if not option_chain_data:
                return pd.DataFrame()
            
            # Parse into standardized format
            df = self.parse_option_chain(option_chain_data, underlying_scrip, underlying_seg, expiry)
            
            return df
            
        except Exception as e:
            logger.error(f"Error in get_option_chain: {e}")
            return pd.DataFrame()
    
    @staticmethod
    def _midnight_after(moment: datetime, days_ahead: int) -> datetime:
        """The 00:00 boundary `days_ahead + 1` days after `moment`'s date."""
        return (moment + timedelta(days=days_ahead + 1)).replace(
            hour=0, minute=0, second=0, microsecond=0)

    def _expiry_cache_deadline(self, exchange: str) -> datetime:
        """
        When a cached expiry list stops being served: 00:00 on the day AFTER
        the asset's next cadence weekday.

        Two things this gets right that the previous "next Tuesday 4 PM" did not.

        CADENCE. Tuesday is the NSE roll; Sensex was the sole BSE asset (it
        returns with the weeklies) and rolls on THURSDAY. A Tuesday deadline served Sensex a
        list containing its dead Thursday expiry every Friday, Monday and
        Tuesday — three trading days a week, every week, with no error beyond one
        unattributed log line. temporal.expiry_cadence_weekday owns that rule.

        MIDNIGHT, NOT 16:00. The exchange still lists an expiry ON its expiry
        day, so a refetch that lands the same afternoon re-caches a date that
        dies hours later — and stamps it valid for another full cycle. Today
        that is masked only because the collection window closes at 15:30 and
        get_expiry_list has exactly one caller inside it, so nothing is awake at
        16:00 to refetch. That is an accident of scheduling, not a design: set
        schedule_config.json "enabled": false and the engine runs continuously,
        the 16:01 refetch happens, and every asset inherits a week-old dead
        expiry. A midnight boundary makes both modes land on the same answer —
        the first call of the following day, when the passed expiry is
        unambiguously in the past.
        """
        now = datetime.now()
        cadence_wd = temporal.expiry_cadence_weekday(exchange)
        # 0 when today IS the cadence day, which still means "expire tomorrow".
        days_ahead = (cadence_wd - now.weekday()) % 7
        return self._midnight_after(now, days_ahead)

    def _stale_cache_retry_deadline(self) -> datetime:
        """
        How long a STALE list may be served after the API refused to refresh it:
        until 00:00 tomorrow, i.e. retry on the next day's first call.

        Deliberately not `_expiry_cache_deadline`. Serving a known-stale list is
        a degradation, and one failed request must not buy a full cycle of it —
        which is exactly what happened here: a single failure at the roll
        extended Nifty's and Sensex's lists by seven days apiece.
        """
        return self._midnight_after(datetime.now(), 0)
    
    @staticmethod
    def _fetch_prior_leaders(sym: str, conn) -> dict:
        """
        The walls each expiry of `sym` held at its most recent oi_ratios row —
        THE INCUMBENCY HINT for oi_marking.mark_oi_leaders_on_filtered_data
        (2026-11-14). On an exact OI tie the strike that held the rank keeps it.

        One indexed query per asset per sweep, GROUP BY expiry. Under MAX() SQLite
        guarantees the bare columns come from the matching row — the guarantee the
        RV daily close already relies on. Keyed exactly as the marker expects:

            {(underlying_symbol, expiry): {'call_1st': …, 'call_2nd': …,
                                           'put_1st':  …, 'put_2nd':  …}}

        No prior row — a fresh database, the first sweep after the roll — yields
        {} and the marker applies the lowest-strike rule alone, which is the
        rule's own fallback rather than a degraded path. A missing wall is stored
        as 0.0, a strike that does not exist, so it can never match a candidate.

        Must run BEFORE this snapshot's oi_ratios row is written, on the same
        connection; collect_asset orders it so.
        """
        rows = conn.execute("""
            SELECT expiry, MAX(timestamp),
                   call_highest_strike, call_second_highest_strike,
                   put_highest_strike,  put_second_highest_strike
            FROM oi_ratios
            WHERE underlying_symbol = ?
            GROUP BY expiry
        """, (sym,)).fetchall()
        return {(sym, r[0]): {'call_1st': r[2], 'call_2nd': r[3],
                              'put_1st': r[4], 'put_2nd': r[5]}
                for r in rows}

    def _calculate_and_store_oi_ratios(self, df: pd.DataFrame, conn) -> bool:
        """
        Calculate OI ratios and store in oi_ratios table

        OI RATIO CALCULATION SYSTEM - Integration with OI processing workflow

        Extracts OI data from records marked with OI leaders and calculates ratios.
        Called after OI marking is complete within same transaction as data collection.

        Args:
            df: DataFrame with completed OI markings (already filtered to ATM±20)
            conn: The caller's OPEN connection. Required, not optional — the ratio
                  write must land in the same transaction as the options_data write
                  that precedes it. Opening a second connection here would make the
                  two writes independently committable, which is precisely the state
                  the comment block in collect_asset exists to rule out.

        Returns:
            True if ratio rows were written, False otherwise.

            A False NEVER raises — a ratio failure must not stop collection, because
            options_data is the irreplaceable raw record while oi_ratios is fully
            derivable from it (the oi column plus the is_highest_* marking flags are
            all stored on options_data). But the caller MUST record the difference:
            a committed snapshot with no ratio row is what the scorer later meets as
            "No OI ratios found", and it used to be invisible outside a log line.

        Integration: Called from OI processing workflow after OI marking completion
        """
        try:
            # The COMPUTATION is oi_marking.compute_oi_ratios — pure, and testable
            # with a hand-built frame. Only the write stays here, because it must
            # land inside the caller's already-open transaction. It has already
            # logged the reason for any empty result (empty frame, no groups, or an
            # exception); all three mapped to False before this split and still do.
            ratio_records = oi_marking.compute_oi_ratios(df)
            if not ratio_records:
                return False

            ratio_df = pd.DataFrame(ratio_records)
            try:
                ratio_df.to_sql('oi_ratios', conn, if_exists='append', index=False)
                logger.info(f"OI RATIOS: Successfully stored {len(ratio_records)} ratio records")
                return True
            except sqlite3.IntegrityError as e:
                # Caught INSIDE the caller's transaction, so execution falls
                # through to its commit() and the snapshot is committed with
                # options_data present and oi_ratios missing. Report it.
                logger.warning(f"OI RATIOS: Constraint violation during ratio insertion: {e}")
                return False

        except Exception as e:
            logger.error(f"OI RATIOS ERROR: Failed to store ratios: {e}")
            # Never raise: options_data is the irreplaceable raw record, oi_ratios is
            # derivable from it. The caller records the shortfall in collection_status.
            return False


# Global engine instance for signal handling
engine_instance = None
running = True


def signal_handler(signum, frame):
    """Handle shutdown signals"""
    global running
    logger.info(f"Received signal {signum}, initiating shutdown...")
    running = False


def main():
    """Main entry point for continuous OI data collection"""
    global engine_instance, running

    # Setup signal handlers
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        logger.info("=" * 60)
        logger.info("OI Data Collection Engine - Autonomous Mode")
        logger.info("=" * 60)

        # Initialize engine
        logger.info("Initializing PersonalDhanClient...")
        engine_instance = PersonalDhanClient()

        # Eagerly ensure historical.db exists at startup so IVCalculator never reads
        # a missing file mid-session.
        #
        # MUST run AFTER PersonalDhanClient above: the extractor's __init__ requires
        # options_database.db to already exist. That ordering belongs to this boot
        # sequence, which is why the call site is here while the guard, the
        # availability flag and the error handling live in eod.py — one owner of the
        # optional HistoricalExtractor import rather than a second copy here.
        eod.ensure_historical_schema()

        # The registry is built and VALIDATED at asset_config import, which
        # happens when this module is imported — so a missing or malformed CSV
        # fails `import engine` long before main() runs. The os.path.exists guard
        # that used to stand here could never fire.
        loaded_assets = get_all_assets()

        if not loaded_assets:
            logger.error("No assets in the registry")
            return 1

        logger.info(f"Loaded {len(loaded_assets)} assets")

        logger.info(
            "Sweep schedule: the front expiry of every asset on every intraday sweep; "
            "one full cycle of every configured expiry after the window closes, "
            "ahead of the end-of-day tasks")

        # Initialize schedule manager
        schedule_manager = ScheduleManager()
        config = schedule_manager.schedule_config

        logger.info("Schedule Configuration:")
        logger.info(f"  - Enabled: {config['enabled']}")
        logger.info(f"  - Schedule Type: {config['schedule_type']}")
        logger.info(f"  - Time Window: {config['start_time']} - {config['end_time']}")

        if not config['enabled']:
            logger.warning("Scheduling is DISABLED - engine will run continuously without schedule restrictions")

        # Main collection loop
        loop_count = 0

        # The once-a-day memory is the on-disk marker, not this process: a restart
        # after the close must find today's run recorded and leave it alone.
        now = datetime.now()
        if (schedule_manager.window_closed_today(now)
                and eod.close_of_day_claimed(now.date())):
            logger.info(f"Today's close-of-day run ({now.date()}) already happened — "
                        f"recorded in {eod.CLOSE_OF_DAY_MARKER}; this restart will not "
                        f"repeat it")

        while running:
            loop_count += 1

            # Check if we should collect now
            if not schedule_manager.should_run_now():
                now = datetime.now()
                if close_of_day_due(schedule_manager, now):
                    run_close_of_day(engine_instance, loaded_assets, now.date())
                    continue
                logger.info("Outside collection window - sleeping for 60 seconds")
                time.sleep(60)
                continue

            logger.info(f"=" * 60)
            logger.info(f"Starting collection loop #{loop_count}")
            logger.info(f"=" * 60)

            success_count = 0
            failed_count = 0

            plan = sweep_plan(loaded_assets)
            logger.info(f"Sweep #{loop_count}: {len(plan)} assets, front expiry")

            for asset, num_expiries, sweep_role in plan:
                if not running:
                    logger.info("Shutdown requested — stopping collection loop")
                    break

                if not schedule_manager.should_run_now():
                    logger.info("Collection window ended mid-loop — stopping")
                    break

                logger.info(
                    f"Collecting: {asset.asset_name} "
                    f"(ID: {asset.asset_id}, {sweep_role}, expiries: {num_expiries})"
                )
                try:
                    success = engine_instance.collect_asset(
                        asset.asset_id, asset.segment_code, num_expiries, sweep_role)
                    if success:
                        success_count += 1
                    else:
                        failed_count += 1
                        logger.warning(f"Failed to collect {asset.asset_name}")
                except Exception as e:
                    failed_count += 1
                    logger.error(f"Error collecting {asset.asset_name}: {e}")

            if not running:
                break

            logger.info(f"Loop #{loop_count} completed: {success_count} success, {failed_count} failed")

            try:
                with engine_instance.get_db_connection() as conn:
                    result = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                    logger.info(f"WAL checkpoint(PASSIVE) result: {result}")
            except Exception as ckpt_err:
                logger.warning(f"WAL checkpoint failed: {ckpt_err}")

            # The second trigger site: a sweep that ran past the close (the loop gate
            # above only sees the NEXT iteration), and the only site that fires when
            # scheduling is disabled and the loop never sleeps. The marker makes a
            # second evaluation on the same day a no-op.
            now = datetime.now()
            if close_of_day_due(schedule_manager, now):
                run_close_of_day(engine_instance, loaded_assets, now.date())

            # No inter-loop sleep: the pacer spaces the next sweep's first request from
            # the previous request's completion, exactly as it spaces every other one.

        logger.info("Engine shutdown complete")
        return 0

    except Exception as e:
        logger.error(f"Fatal error in main loop: {e}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    import sys
    sys.exit(main())
