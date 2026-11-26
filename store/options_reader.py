"""
Options Database Reader

Single read-only reader for options_database.db.
Used by GEXCalculator and IVCalculator.

Read: options_database.db (read-only)
Write: None
"""

import logging
import os
from contextlib import contextmanager
from typing import Optional, List

import pandas as pd

from store import db

logger = logging.getLogger(__name__)


class OptionsReader:
    """
    Read-only reader for options_database.db.

    Connection pattern matches ComponentCalculator._get_source_connection()
    """

    def __init__(self, source_db: str = "data/options_database.db"):
        self.source_db = source_db

        if not os.path.exists(self.source_db):
            raise FileNotFoundError(f"Source database not found: {self.source_db}")

        logger.info(f"OptionsReader initialized: {self.source_db}")

    @contextmanager
    def _get_connection(self):
        """Read-only connection to options_database.db. db.py owns the settings."""
        with db.read_only(self.source_db) as conn:
            yield conn

    def get_latest_snapshot(self, underlying_symbol: str, expiry: str) -> Optional[pd.DataFrame]:
        """
        Get all strikes at the most recent timestamp for an asset/expiry.

        ⚠ bid_price AND ask_price ARE REQUIRED, NOT DECORATION. This is the LIVE
        path's only snapshot loader — IVCalculator and GEXCalculator both come
        through here — and the quote-quality gate
        (`iv_calculator._quote_is_usable`) reads exactly those two columns. Omit
        them and `row.get('bid_price')` is None for every contract, so the gate
        refuses every contract and no asset gets an IV reading at all (until
        2026-11-16 it fell through to a `last_price` floor instead).

        That is not hypothetical: it was the state until 2026-08-27. A market
        quoted bid 1 / ask 6 on a 100 spot implies 19.90 vol points of
        uncertainty against a 1.0-vol-point threshold, and it was ADMITTED live
        while the backfill path — which selects the quotes explicitly, see
        eod/backfill_signals.load_snapshot — rejected it. Two different
        measurements were going into one z-history.

        Nothing in this file reads them, which is precisely why they look
        removable. They are consumed downstream. Do not drop them.

        Args:
            underlying_symbol: e.g., 'asset_13_IDX_I'
            expiry: e.g., '2026-02-20'

        Returns:
            DataFrame with option chain at latest timestamp, or None
        """
        with self._get_connection() as conn:
            df = pd.read_sql_query(
                "SELECT timestamp, strike, option_type, last_price, "
                "       bid_price, ask_price, "
                "       volume, oi, daily_oi_change, "
                "       iv, gamma, underlying_price "
                "FROM options_data "
                "WHERE underlying_symbol = ? AND expiry = ? "
                "  AND timestamp = (SELECT MAX(timestamp) FROM options_data "
                "                   WHERE underlying_symbol = ? AND expiry = ?) "
                "ORDER BY strike ASC",
                conn,
                params=[underlying_symbol, expiry, underlying_symbol, expiry]
            )

        if len(df) == 0:
            return None

        return df

    def get_expiry_list(self, underlying_symbol: str) -> List[str]:
        """
        Get list of distinct expiry dates for an asset, ordered ascending.

        Args:
            underlying_symbol: e.g., 'asset_13_IDX_I'

        Returns:
            List of expiry date strings
        """
        with self._get_connection() as conn:
            df = pd.read_sql_query(
                "SELECT DISTINCT expiry FROM options_data "
                "WHERE underlying_symbol = ? ORDER BY expiry ASC",
                conn,
                params=[underlying_symbol]
            )

        return df['expiry'].tolist()

    def get_spot_price(self, underlying_symbol: str, expiry: str) -> Optional[float]:
        """
        Get underlying_price from the latest snapshot.

        Args:
            underlying_symbol: e.g., 'asset_13_IDX_I'
            expiry: e.g., '2026-02-20'

        Returns:
            Spot price as float, or None
        """
        with self._get_connection() as conn:
            df = pd.read_sql_query(
                "SELECT underlying_price FROM options_data "
                "WHERE underlying_symbol = ? AND expiry = ? "
                "ORDER BY timestamp DESC LIMIT 1",
                conn,
                params=[underlying_symbol, expiry]
            )

        if len(df) == 0 or pd.isna(df['underlying_price'].iloc[0]):
            return None

        price = df['underlying_price'].iloc[0]
        return price if price > 0 else None
