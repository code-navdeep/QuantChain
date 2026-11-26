"""
Gamma Metrics Calculator (Perfiliev unified pipeline)

Computes four gamma metrics from a single per-strike pass:
  1. Absolute Gamma (top 3)  — pinning magnet
  2. Call Wall                — resistance level
  3. Put Wall                 — support level
  4. Zero Gamma               — regime flip (stabilizing <-> destabilizing)

Per-contract formula: gex = gamma * oi * spot * 0.01
Dealer sign convention (Indian market microstructure):
  call_contribution = -(gamma_CE * oi_CE * spot * 0.01)   # negative
  put_contribution  = +(gamma_PE * oi_PE * spot * 0.01)   # positive

  In Indian index options, retail predominantly BUYS calls (directional speculation)
  and increasingly SELLS puts (theta income strategies). Dealers therefore hold the
  opposite: SHORT calls (negative gamma → negative contribution) and LONG puts
  (positive gamma → positive contribution). This is the inverse of the US/Perfiliev
  convention, where retail sells covered calls to dealers (dealers long calls = positive
  contribution) and buys puts for protection (dealers short puts = negative contribution).

  Result: net_gex = -call_gex + put_gex
    POSITIVE regime (put-dominated): dealers net long gamma → stabilizing.
      Empirically: large put OI at support = market holds the level. ✓
    NEGATIVE regime (call-dominated): dealers net short gamma → destabilizing.
      Empirically: heavy call OI overhead = uncertain, volatile market. ✓
  This aligns with a gamma-weighted PCR interpretation: put GEX > call GEX ≈ PCR > 1
  in GEX terms, which is the traditional bullish/stable signal for Indian markets.

  Note: for stocks (monthly expiry only, 90%+ OI in front month), Dhan's API gamma is
  co-sampled with spot in the same snapshot — there is no staleness issue. The
  zero-gamma crossing is found by linear interpolation between bracketing strikes,
  which is accurate near current spot where gamma is stable.

Liquidity filter: contracts with oi <= 100 are excluded.

Read:  options_database.db via OptionsReader (live mode, single-expiry)
Write: gex_signals.db (gex_signals)

⚠ FRONT MONTH ONLY — since 2026-11-16, at every hour of the day and in the replay.
  GEX used to sum the gammas of every expiry the engine had collected for an asset,
  waiting in a cycle buffer until all of them had arrived. Two things ended that.
  The back expiries are now fetched once a day, after the close, because Dhan's
  option-chain endpoint sustains ~11 requests a minute and the front expiry alone
  for 84 assets takes that whole budget. And a metric whose definition switched
  between "front month" during the day and "whole book" after the close would be
  two metrics under one name. The user's call (2026-11-16): the back months carry
  little open interest in Indian stock options, so the front month IS the book that
  matters, and one definition beats two.

  So GEX computes on every FRONT-expiry snapshot as it arrives — ~7.4 min apart
  intraday, then the post-close one — writes six rows per computation, and records
  ONE expiry. Every row still carries the spot price of its snapshot, which is
  what the dashboard's panel header and overlay price chart read; that is why GEX
  must keep running intraday at all.

  Live mode: the arriving expiry must be the asset's FRONT expiry — the earliest
  one not yet passed — and anything else is skipped. Backfill mode passes a single-expiry frame carrying an 'expiry'
  column. A frame carrying MORE than one expiry is refused: a programming error
  now, not a case.
"""

import sqlite3
import pandas as pd
import numpy as np
import logging
import os
from typing import Dict, List, Optional
from contextlib import contextmanager

from datetime import date

from store import db
from store.options_reader import OptionsReader

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# The gex_signals column inventory — ONE origin for the DDL, _signal_base and
# the writer.
#
# ⚠ WHY THIS EXISTS. These names were hand-written in FIVE places, and one of
# them fails SILENTLY: `_write_rows` builds each row as
# `tuple(s.get(c) for c in cols)`, so a column missing from that list exists in
# the table, is carried in the dict, and is never written. That defect has
# already shipped — when the table still carried extra-expiry slots, `expiry_5`
# was absent from `cols` while a six-expiry cycle was being computed from all
# six, so the row recorded five.
#
# It stays HERE rather than becoming a root module because nothing else needs
# it: the dashboard's GEX queries select only scalars (spot_price, metric_type,
# rank, metric_value, regime).
#
# ⚠ THE TYPE TRAVELS WITH THE NAME, deliberately. If the spec held names only,
# the DDL would still hand-write its types — and could drift in column ORDER
# from the INSERT, which binds positionally. That writes values into the wrong
# columns with nothing raised, which is worse than the defect above.
#
# ONE expiry per row since 2026-11-16. GEX is front-month only, so the
# `expiry_1`…`expiry_5` slots that recorded the other expiries of a cycle, and
# the coupling that sized them off asset_config.MAX_NUMBER_EXPIRIES, are gone.
# ---------------------------------------------------------------------------

def _column_spec() -> tuple:
    """`(name, sql_type)` for every column of gex_signals, in storage order."""
    return (
        ('timestamp', 'TEXT NOT NULL'),
        ('underlying_symbol', 'TEXT NOT NULL'),
        ('expiry', 'TEXT NOT NULL'),
        ('metric_type', 'TEXT NOT NULL'),
        ('rank', 'INTEGER NOT NULL'),
        ('spot_price', 'REAL'),
        ('strike_price', 'REAL'),
        ('metric_value', 'REAL'),
        ('distance_pct', 'REAL'),
        ('distance_absolute', 'REAL'),
        ('regime', 'TEXT'),
        ('strike_ce_gamma', 'REAL'),
        ('strike_pe_gamma', 'REAL'),
        ('strike_ce_oi', 'INTEGER'),
        ('strike_pe_oi', 'INTEGER'),
    )


def gex_columns() -> tuple:
    """Every gex_signals column name, in storage order."""
    return tuple(name for name, _ in _column_spec())


class GEXCalculator:
    """
    Perfiliev-style gamma metrics calculator.
    Reads options_database.db (live) or pre-loaded DataFrames (backfill).
    Writes gex_signals in gex_signals.db (persistent, symmetric with iv_signals.db).
    """

    OI_LIQUIDITY_THRESHOLD = 100
    ABS_GAMMA_TOP_N = 3

    def __init__(self,
                 source_db: str = "data/options_database.db",
                 gex_signals_db: str = "data/gex_signals.db"):
        self.source_db = source_db
        self.gex_signals_db = gex_signals_db
        self._initialized = False

    # ------------------------------------------------------------------
    # Initialization / connections
    # ------------------------------------------------------------------
    def _ensure_initialized(self):
        if not self._initialized:
            if not os.path.exists(self.source_db):
                raise FileNotFoundError(f"Source database not found: {self.source_db}")
            self.reader = OptionsReader(source_db=self.source_db)
            self._init_signals_database()
            self._initialized = True
            logger.info(f"GEXCalculator initialized")
            logger.info(f"Source DB:  {self.source_db}")
            logger.info(f"GEX Signals DB: {self.gex_signals_db}")

    @contextmanager
    def _get_signals_connection(self):
        """Read-write connection to gex_signals.db. db.py owns the settings."""
        with db.read_write(self.gex_signals_db) as conn:
            yield conn

    def _init_signals_database(self):
        """Create gex_signals table if not exists."""
        os.makedirs(os.path.dirname(self.gex_signals_db) or '.', exist_ok=True)

        # Generated from _column_spec, so the DDL and the INSERT cannot disagree
        # about which columns exist or what order they are in.
        col_defs = ",\n                    ".join(
            f"{name} {sql_type}" for name, sql_type in _column_spec())

        with self._get_signals_connection() as conn:
            conn.executescript(f'''
                CREATE TABLE IF NOT EXISTS gex_signals (
                    {col_defs},
                    PRIMARY KEY (underlying_symbol, expiry, metric_type, rank, timestamp)
                );

                CREATE INDEX IF NOT EXISTS idx_gex_symbol_time
                ON gex_signals(underlying_symbol, timestamp DESC);

                CREATE INDEX IF NOT EXISTS idx_gex_metric
                ON gex_signals(metric_type, timestamp DESC);
            ''')
            conn.commit()

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------
    def process_live_snapshot(self, underlying_symbol: str, expiry: str,
                              snapshot: pd.DataFrame = None):
        """
        Live mode: called by oi_daemon per (symbol, expiry) on every arrival.
        Computes when `expiry` is the asset's FRONT expiry and skips otherwise —
        GEX is front-month only (module docstring), so a back expiry's snapshot,
        which arrives once a day after the close, is not its business. No buffer
        and no cycle: one snapshot in, six rows out.

        Backfill mode: caller pre-supplies a single-expiry DataFrame with an
        'expiry' column. Pipeline runs immediately.
        """
        try:
            self._ensure_initialized()

            # Backfill mode detection: pre-supplied DF with 'expiry' column
            if snapshot is not None and 'expiry' in snapshot.columns:
                if len(snapshot) == 0:
                    return
                spot = float(snapshot['underlying_price'].iloc[0])
                timestamp = str(snapshot['timestamp'].iloc[0])
                self._run_pipeline_and_write(snapshot, underlying_symbol,
                                             timestamp, spot)
                return

            # Live mode. `>=`, not `>`: a contract trades until 15:30 on its own
            # expiry day and is still the front month then — the rule the engine's
            # past-expiry filter (get_expiry_list) applies, so "front month" means
            # one thing everywhere.
            today = date.today().isoformat()
            future = [e for e in self.reader.get_expiry_list(underlying_symbol)
                      if e >= today]
            if not future or expiry != future[0]:
                logger.debug(f"GEX: {underlying_symbol} {expiry} is not the front "
                             f"expiry — skipped")
                return

            if snapshot is None:
                snapshot = self.reader.get_latest_snapshot(underlying_symbol, expiry)

            if snapshot is None or len(snapshot) == 0:
                logger.warning(f"No snapshot for GEX: {underlying_symbol} {expiry}")
                return

            frame = snapshot.copy()
            frame['expiry'] = expiry
            timestamp = str(frame['timestamp'].iloc[0])
            spot = float(frame['underlying_price'].iloc[0])
            self._run_pipeline_and_write(frame, underlying_symbol, timestamp, spot)

        except Exception as e:
            logger.error(f"Error processing GEX for {underlying_symbol} {expiry}: {e}")
            import traceback
            traceback.print_exc()

    # ------------------------------------------------------------------
    # Pipeline
    # ------------------------------------------------------------------
    def _run_pipeline_and_write(self, frame: pd.DataFrame,
                                underlying_symbol: str,
                                timestamp: str,
                                spot: float):
        if spot <= 0:
            logger.warning(f"Invalid spot for {underlying_symbol}: {spot}")
            return

        # ONE expiry, by contract. GEX summed every collected expiry until
        # 2026-11-16 and recorded the extras in five slots; it is front-month
        # only now, and a frame carrying two expiries can only mean a caller
        # still combining them — a programming error, refused, never summed.
        expiries = sorted(frame['expiry'].unique())
        if len(expiries) != 1:
            logger.error(
                f"GEX refuses a frame with {len(expiries)} expiries for "
                f"{underlying_symbol} ({expiries}): front-month only since 2026-11-16")
            return
        expiry = expiries[0]

        per_strike = self._compute_per_strike_gex(frame, spot)
        if per_strike.empty:
            logger.debug(f"No per-strike GEX for {underlying_symbol} {expiry}")
            return

        signals: List[Dict] = []
        signals += self._reduce_abs_gamma_top3(per_strike, spot, underlying_symbol,
                                               expiry, timestamp)
        signals += self._reduce_call_wall(per_strike, spot, underlying_symbol,
                                          expiry, timestamp)
        signals += self._reduce_put_wall(per_strike, spot, underlying_symbol,
                                         expiry, timestamp)
        signals += self._reduce_zero_gamma(per_strike, spot, underlying_symbol,
                                           expiry, timestamp)

        self._write_rows(signals)

        logger.info(
            f"GEX: {underlying_symbol} {expiry} - "
            f"{len(signals)} rows ({len(per_strike)} strikes)"
        )

    def _compute_per_strike_gex(self, df: pd.DataFrame, spot: float) -> pd.DataFrame:
        """
        Apply liquidity filter, compute per-row contribution, group by strike,
        pivot CE/PE into separate columns, derive total_gex and net_gex.
        """
        df = df.copy()
        df = df[(df['oi'] > self.OI_LIQUIDITY_THRESHOLD) &
                (df['gamma'] > 0) &
                (df['underlying_price'] > 0)]
        if df.empty:
            return pd.DataFrame()

        df['contribution'] = df['gamma'] * df['oi'] * spot * 0.01

        ce = df[df['option_type'] == 'CE'].groupby('strike').agg(
            call_gex=('contribution', 'sum'),
            strike_ce_gamma=('gamma', 'sum'),
            strike_ce_oi=('oi', 'sum'),
        )
        pe = df[df['option_type'] == 'PE'].groupby('strike').agg(
            put_gex=('contribution', 'sum'),
            strike_pe_gamma=('gamma', 'sum'),
            strike_pe_oi=('oi', 'sum'),
        )
        per_strike = ce.join(pe, how='outer').fillna(0).reset_index()
        per_strike['total_gex'] = per_strike['call_gex'] + per_strike['put_gex']
        per_strike['net_gex'] = -per_strike['call_gex'] + per_strike['put_gex']
        return per_strike

    # ------------------------------------------------------------------
    # Reductions
    # ------------------------------------------------------------------
    def _row_diagnostics(self, row) -> Dict:
        return {
            'strike_ce_gamma': float(round(row['strike_ce_gamma'], 6)),
            'strike_pe_gamma': float(round(row['strike_pe_gamma'], 6)),
            'strike_ce_oi': int(row['strike_ce_oi']),
            'strike_pe_oi': int(row['strike_pe_oi']),
        }

    def _signal_base(self, underlying_symbol, expiry_key, timestamp, spot,
                     strike, metric_value, metric_type, rank, regime=None):
        if strike is not None:
            distance_absolute = float(round(spot - strike, 2))
            distance_pct = float(round(abs(distance_absolute) / spot * 100, 4))
            strike_out = float(strike)
        else:
            distance_absolute = None
            distance_pct = None
            strike_out = None
        # Every key here must be a column in _column_spec. A hand-written key
        # that does not match is not an error — `_write_rows` simply drops it,
        # leaving the column NULL for ever.
        return {
            'timestamp': timestamp,
            'underlying_symbol': underlying_symbol,
            'expiry': expiry_key,
            'metric_type': metric_type,
            'rank': rank,
            'spot_price': float(round(spot, 2)),
            'strike_price': strike_out,
            'metric_value': float(round(metric_value, 6)) if metric_value is not None else None,
            'distance_pct': distance_pct,
            'distance_absolute': distance_absolute,
            'regime': regime,
        }

    def _reduce_abs_gamma_top3(self, per_strike, spot, sym, exp, ts) -> List[Dict]:
        top = per_strike.nlargest(self.ABS_GAMMA_TOP_N, 'total_gex')
        out = []
        for rank, (_, row) in enumerate(top.iterrows(), start=1):
            sig = self._signal_base(sym, exp, ts, spot, row['strike'],
                                    row['total_gex'], 'abs_gamma', rank)
            sig.update(self._row_diagnostics(row))
            out.append(sig)
        return out

    def _reduce_call_wall(self, per_strike, spot, sym, exp, ts) -> List[Dict]:
        if per_strike['call_gex'].max() <= 0:
            return []
        winner = per_strike.loc[per_strike['call_gex'].idxmax()]
        sig = self._signal_base(sym, exp, ts, spot, winner['strike'],
                                winner['call_gex'], 'call_wall', 1)
        sig.update(self._row_diagnostics(winner))
        return [sig]

    def _reduce_put_wall(self, per_strike, spot, sym, exp, ts) -> List[Dict]:
        if per_strike['put_gex'].max() <= 0:
            return []
        winner = per_strike.loc[per_strike['put_gex'].idxmax()]
        sig = self._signal_base(sym, exp, ts, spot, winner['strike'],
                                winner['put_gex'], 'put_wall', 1)
        sig.update(self._row_diagnostics(winner))
        return [sig]

    def _reduce_zero_gamma(self, per_strike, spot, sym, exp, ts) -> List[Dict]:
        sorted_df = per_strike.sort_values('strike').reset_index(drop=True)

        zero_level = None
        for i in range(len(sorted_df) - 1):
            ng_i = sorted_df.loc[i, 'net_gex']
            ng_j = sorted_df.loc[i + 1, 'net_gex']
            if ng_i * ng_j < 0:
                s_below = sorted_df.loc[i, 'strike']
                s_above = sorted_df.loc[i + 1, 'strike']
                if ng_j != ng_i:
                    zero_level = s_above - (s_above - s_below) * ng_j / (ng_j - ng_i)
                else:
                    zero_level = (s_below + s_above) / 2
                break

        sum_net = float(sorted_df['net_gex'].sum())
        if zero_level is None:
            regime = 'MONOTONIC'
        elif sum_net > 0:
            regime = 'POSITIVE'
        elif sum_net < 0:
            regime = 'NEGATIVE'
        else:
            regime = 'NEUTRAL'

        metric_value = 0.0 if zero_level is not None else None
        sig = self._signal_base(sym, exp, ts, spot, zero_level, metric_value,
                                'zero_gamma', 1, regime=regime)
        sig.update({
            'strike_ce_gamma': None,
            'strike_pe_gamma': None,
            'strike_ce_oi': None,
            'strike_pe_oi': None,
        })
        return [sig]

    # ------------------------------------------------------------------
    # Writer
    # ------------------------------------------------------------------
    def _write_rows(self, signals: List[Dict]):
        if not signals:
            return
        # ⚠ THE LIST THAT DROPS COLUMNS SILENTLY. `tuple(s.get(c) for c in cols)`
        # binds positionally against this, so a column in the DDL and in the
        # signal dict but absent here is permanently NULL with nothing raised.
        # That is how expiry_5 was lost. Same origin as the DDL now.
        cols = gex_columns()
        placeholders = ','.join(['?'] * len(cols))
        sql = (f"INSERT OR REPLACE INTO gex_signals ({','.join(cols)}) "
               f"VALUES ({placeholders})")
        rows = [tuple(s.get(c) for c in cols) for s in signals]
        try:
            with self._get_signals_connection() as conn:
                conn.executemany(sql, rows)
                conn.commit()
                logger.debug(f"Stored {len(rows)} GEX signal rows")
        except sqlite3.Error as e:
            logger.error(f"Failed to store GEX signals: {e}")
            raise
