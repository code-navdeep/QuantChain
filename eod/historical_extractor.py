"""
Historical Snapshot Extractor

Extracts full daily option chain snapshots from options_database.db and stores
them in data/historical.db for backfilling GEX/IV calculators.

Critical: options_database.db is deleted monthly. This script preserves
complete daily snapshots so calculators can backfill without needing the
live system to run for 20+ days.

Read: options_database.db (read-only)
Write: historical.db (daily_snapshots table)

Usage:
    python -m eod.historical_extractor                    # Extract all dates
    python -m eod.historical_extractor --today-only       # Extract today only
"""

import sqlite3
import pandas as pd
import logging
import os
import sys
import argparse
from contextlib import contextmanager
from datetime import date

# Project root: one level up from eod/. Must be on sys.path before the project
# imports below, so this module works when run by path rather than with -m
# (`python eod/historical_extractor.py`, where sys.path[0] is eod/).
# Unaffected by the move — this file sat one level down in scripts/ too.
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from store import db  # noqa: E402
from market.strikes import atm_window_strikes  # noqa: E402
from market.timeblocks import sql_from_open_gate  # noqa: E402

logger = logging.getLogger(__name__)


class HistoricalExtractor:
    """
    Extracts full daily option chain snapshots from options_database.db
    to historical.db.

    Idempotent: uses INSERT OR REPLACE so re-runs are safe.
    """

    def __init__(self,
                 source_db: str = None,
                 historical_db: str = None):
        source_db = source_db or os.path.join(PROJECT_ROOT, "data", "options_database.db")
        historical_db = historical_db or os.path.join(PROJECT_ROOT, "data", "historical.db")
        self.source_db = source_db
        self.historical_db = historical_db

        if not os.path.exists(self.source_db):
            raise FileNotFoundError(f"Source database not found: {self.source_db}")

        self._init_historical_database()
        logger.info(f"HistoricalExtractor initialized")
        logger.info(f"Source DB: {self.source_db}")
        logger.info(f"Historical DB: {self.historical_db}")

    @contextmanager
    def _get_source_connection(self):
        """Read-only connection to options_database.db. db.py owns the settings."""
        with db.read_only(self.source_db) as conn:
            yield conn

    @contextmanager
    def _get_historical_connection(self):
        """Read-write connection to historical.db. db.py owns the settings."""
        with db.read_write(self.historical_db) as conn:
            yield conn

    def _init_historical_database(self):
        """Create daily_snapshots table if not exists"""
        # Ensure data directory exists
        os.makedirs(os.path.dirname(self.historical_db) or '.', exist_ok=True)

        with self._get_historical_connection() as conn:
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS daily_snapshots (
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
                    -- Day-over-day cumulative level, copied from options_data.
                    -- Renamed from oi_change 2026-08-10; the two schemas must agree.
                    daily_oi_change INTEGER,
                    iv REAL,
                    delta REAL,
                    gamma REAL,
                    theta REAL,
                    vega REAL,
                    underlying_price REAL,
                    underlying_symbol TEXT NOT NULL,
                    PRIMARY KEY (underlying_symbol, date, expiry, strike, option_type)
                );

                CREATE INDEX IF NOT EXISTS idx_snapshots_symbol_date
                ON daily_snapshots(underlying_symbol, date DESC);
            ''')
            conn.commit()

    STRIKE_RANGE = 20  # Half-width of the ATM window: 2 * STRIKE_RANGE strikes total.

    def _filter_atm_strikes(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Filter each (underlying_symbol, date) group to its ATM±STRIKE_RANGE
        window — `2 * STRIKE_RANGE` strikes total: the bracket pair plus
        STRIKE_RANGE-1 further below the lower bracket and STRIKE_RANGE-1
        further above the upper bracket. Mirrors engine.py's filter.
        """
        if df.empty:
            return df

        filtered_groups = []

        for (symbol, date), group in df.groupby(['underlying_symbol', 'date']):
            underlying_price = group['underlying_price'].iloc[0]
            if underlying_price <= 0:
                filtered_groups.append(group)
                continue

            strikes = sorted(group['strike'].unique())
            if not strikes:
                filtered_groups.append(group)
                continue

            # Window arithmetic is shared with engine._filter_strikes_for_oi_processing
            # via utils — these two MUST agree or the archived RV history and the
            # scorer are built from different strike sets. See the note in
            # market/strikes.py.
            selected_strikes = atm_window_strikes(strikes, underlying_price, self.STRIKE_RANGE)

            filtered_groups.append(group[group['strike'].isin(selected_strikes)])

        return pd.concat(filtered_groups, ignore_index=True)

    def _write_snapshots(self, hist_conn: sqlite3.Connection, df: pd.DataFrame) -> None:
        """INSERT OR REPLACE snapshot rows — idempotent, safe to re-run."""
        cols = list(df.columns)
        placeholders = ', '.join(['?'] * len(cols))
        sql = (f"INSERT OR REPLACE INTO daily_snapshots ({', '.join(cols)}) "
               f"VALUES ({placeholders})")
        rows = [tuple(r) for r in df.itertuples(index=False, name=None)]
        hist_conn.executemany(sql, rows)
        hist_conn.commit()

    def extract_all(self):
        """
        Extract full daily option chain snapshots for ALL assets and ALL dates
        in options_database.db.

        For each (underlying_symbol, expiry, date), gets ALL rows at the day's LAST
        timestamp from the 09:15 open onward — i.e., the complete option chain
        snapshot at end of day.

        ⚠ FLOOR, NOT WINDOW — since 2026-11-16. The engine fetches every asset's
        three expiries once a day AFTER the close (~15:30 to ~15:52), and those
        rows are the day's last snapshot of each expiry and the IV layer's daily
        observation; the back expiries exist on no other row that day. A session
        ceiling would drop them and leave the replay and every backfill with the
        front expiry alone. The ceiling used to be load-bearing because the only
        reader selecting these rows by time block was the IV window, and a
        15:30:0x row belongs to no block; that window is time-based now
        (iv_calculator.OBSERVATION_FROM_MINUTE), so the hazard is gone. The
        pre-open side stays gated: nothing collects before 09:15 on purpose.

        Idempotent: INSERT OR REPLACE handles re-runs safely.
        """
        try:
            with self._get_source_connection() as source_conn:
                df = pd.read_sql_query(f"""
                    SELECT
                        date(t1.timestamp) as date,
                        t1.timestamp,
                        t1.symbol,
                        t1.strike,
                        t1.option_type,
                        t1.expiry,
                        t1.last_price,
                        t1.bid_price,
                        t1.ask_price,
                        t1.volume,
                        t1.oi,
                        t1.previous_oi,
                        t1.daily_oi_change,
                        t1.iv,
                        t1.delta,
                        t1.gamma,
                        t1.theta,
                        t1.vega,
                        t1.underlying_price,
                        t1.underlying_symbol
                    FROM options_data t1
                    INNER JOIN (
                        SELECT underlying_symbol, expiry, date(timestamp) as dt, MAX(timestamp) as max_ts
                        FROM options_data
                        WHERE {sql_from_open_gate('timestamp')}
                        GROUP BY underlying_symbol, expiry, date(timestamp)
                    ) t2 ON t1.underlying_symbol = t2.underlying_symbol
                        AND t1.expiry = t2.expiry
                        AND t1.timestamp = t2.max_ts
                """, source_conn)

            if len(df) == 0:
                logger.warning("No data found in options_database.db for extraction")
                return

            # Filter to the ATM±20 window (40 strikes per group).
            raw_count = len(df)
            df = self._filter_atm_strikes(df)
            logger.info(f"Strike filter: {raw_count} → {len(df)} rows (ATM±{self.STRIKE_RANGE})")

            # Store to historical.db
            with self._get_historical_connection() as hist_conn:
                self._write_snapshots(hist_conn, df)

            unique_assets = df['underlying_symbol'].nunique()
            unique_dates = df['date'].nunique()
            logger.info(
                f"Extracted {len(df)} snapshot rows: "
                f"{unique_assets} assets x {unique_dates} dates"
            )

        except Exception as e:
            logger.error(f"Error in extract_all: {e}")
            import traceback
            traceback.print_exc()

    def extract_today(self):
        """
        Extract only today's option chain snapshot. Lightweight version for daily
        scheduled use — this is the path eod.py runs after the post-close cycle,
        so it produces the archived rows in practice.

        ⚠ Floor-gated for the same reason as extract_all: the day's last row per
        expiry is the post-close one by design, and it must be kept.
        """
        try:
            with self._get_source_connection() as source_conn:
                df = pd.read_sql_query(f"""
                    SELECT
                        date(t1.timestamp) as date,
                        t1.timestamp,
                        t1.symbol,
                        t1.strike,
                        t1.option_type,
                        t1.expiry,
                        t1.last_price,
                        t1.bid_price,
                        t1.ask_price,
                        t1.volume,
                        t1.oi,
                        t1.previous_oi,
                        t1.daily_oi_change,
                        t1.iv,
                        t1.delta,
                        t1.gamma,
                        t1.theta,
                        t1.vega,
                        t1.underlying_price,
                        t1.underlying_symbol
                    FROM options_data t1
                    INNER JOIN (
                        SELECT underlying_symbol, expiry, MAX(timestamp) as max_ts
                        FROM options_data
                        WHERE date(timestamp) = ?
                          AND {sql_from_open_gate('timestamp')}
                        GROUP BY underlying_symbol, expiry
                    ) t2 ON t1.underlying_symbol = t2.underlying_symbol
                        AND t1.expiry = t2.expiry
                        AND t1.timestamp = t2.max_ts
                """, source_conn, params=[date.today().isoformat()])

            if len(df) == 0:
                logger.info("No data for today yet")
                return

            # Filter to the ATM±20 window (40 strikes per group).
            raw_count = len(df)
            df = self._filter_atm_strikes(df)
            logger.info(f"Strike filter: {raw_count} → {len(df)} rows (ATM±{self.STRIKE_RANGE})")

            # Store to historical.db
            with self._get_historical_connection() as hist_conn:
                self._write_snapshots(hist_conn, df)

            unique_assets = df['underlying_symbol'].nunique()
            logger.info(f"Extracted today's snapshots: {len(df)} rows for {unique_assets} assets")

        except Exception as e:
            logger.error(f"Error in extract_today: {e}")
            import traceback
            traceback.print_exc()

    def get_stats(self):
        """Print summary of historical.db contents"""
        try:
            with self._get_historical_connection() as conn:
                df = pd.read_sql_query(
                    "SELECT underlying_symbol, COUNT(DISTINCT date) as days, "
                    "COUNT(*) as rows, "
                    "MIN(date) as first_date, MAX(date) as last_date "
                    "FROM daily_snapshots GROUP BY underlying_symbol "
                    "ORDER BY days DESC",
                    conn
                )

            if len(df) == 0:
                print("historical.db is empty")
                return

            total_rows = df['rows'].sum()
            print(f"\nhistorical.db: {len(df)} assets, {total_rows} total rows")
            print(f"{'Asset':<30} {'Days':>5} {'Rows':>8} {'First':>12} {'Last':>12}")
            print("-" * 75)
            for _, row in df.iterrows():
                print(f"{row['underlying_symbol']:<30} {row['days']:>5} {row['rows']:>8} "
                      f"{row['first_date']:>12} {row['last_date']:>12}")

        except Exception as e:
            logger.error(f"Error getting stats: {e}")


def main():
    """Main entry point for standalone execution"""
    parser = argparse.ArgumentParser(description='Historical Snapshot Extractor')
    default_source = os.path.join(PROJECT_ROOT, "data", "options_database.db")
    default_historical = os.path.join(PROJECT_ROOT, "data", "historical.db")
    parser.add_argument('--source-db', default=default_source,
                        help=f'Path to source database (default: {default_source})')
    parser.add_argument('--historical-db', default=default_historical,
                        help=f'Path to historical database (default: {default_historical})')
    parser.add_argument('--today-only', action='store_true',
                        help='Extract only today, not full history')
    parser.add_argument('--stats', action='store_true',
                        help='Print historical.db summary')
    args = parser.parse_args()

    # Setup logging for standalone execution
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )

    extractor = HistoricalExtractor(
        source_db=args.source_db,
        historical_db=args.historical_db
    )

    if args.stats:
        extractor.get_stats()
    elif args.today_only:
        extractor.extract_today()
    else:
        extractor.extract_all()
        extractor.get_stats()


if __name__ == "__main__":
    main()
