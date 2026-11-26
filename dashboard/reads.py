"""
reads — the dashboard's database access, and the paths it reads from.

READ-ONLY, always. The dashboard writes nothing; `db.read_only` enforces it at
the connection.

These were spread over seven clusters in `app.py` with UI builders between them,
which is how the error-handling protocol drifted in the first place. Gathered
here, one property is checkable at a glance: **every reader in this module is
two-tier.**

    if not os.path.exists(PATH): return <empty>      # cold start, not a fault
    with db.read_only(PATH, ...) as conn:  ...
    except sqlite3.OperationalError:  logger.warning(...)   # lock / EOD VACUUM
    except Exception:                 logger.exception(...) # a defect + traceback

⚠ ALL THREE OUTCOMES LOOK IDENTICAL ON SCREEN — file absent, locked, or broken
all render the same empty card. The two tiers exist so `data/logs/dashboard.log`
can tell them apart, and that is their ONLY job. Judge any change to them by what
the log can still distinguish, never by what the screen shows.

⚠ THE GUARD IS NOT OPTIONAL. `db.connect_ro` RAISES on a missing file,
deliberately — a plain `sqlite3.connect` silently CREATES an empty database, so a
reader pointed at a wrong path would quietly succeed and return nothing for ever.
Every read site therefore carries its own `os.path.exists` and returns whatever
empty result it already returns.

⚠ THREE READ SITES ARE DELIBERATELY NOT IN THIS MODULE, and must not be moved
here to "finish the job":

    scores._query_latest_scores                    no handler at all
    charts.get_historical_snapshots_with_index_scores   OperationalError only
    drawers.history_load_from_db                       OperationalError only

Each lives with its builder because a broad catch there would return a value that
asserts something FALSE rather than merely empty — "this index has no data",
"nothing ever alerted", "the scores table is empty". A broad catch is correct only
where the empty value it returns is indistinguishable in meaning from a genuine
empty result.
"""

import logging
import os
import sqlite3
from datetime import datetime, timedelta

from store import db
from store import alert_store
from market import iv_rules
from dashboard.selectors import _iv_z_columns

logger = logging.getLogger(__name__)

# Database paths. Relative to the WORKING directory — the containers set
# WORKDIR /app with ./data bind-mounted there. Never derived from __file__: a
# path built from a module's own location breaks silently the moment the module
# moves.
DB_PATH = "data/component_scores.db"
GEX_SIGNALS_DB_PATH = "data/gex_signals.db"
IV_SIGNALS_DB_PATH = "data/iv_signals.db"
ALERTS_DB_PATH = "data/alerts_oi.db"
HISTORICAL_DB_PATH = "data/historical.db"


# ============================================================================
# gex_signals.db
# ============================================================================

def get_detail_gex_bundle(underlying_symbol, expiry):
    """
    One gex_signals connection → (latest spot ignoring expiry, latest gex rows for expiry).

    Batches the detail panel's two gex_signals reads (spot header + GEX card) into a
    single connection. Spot is fetched ignoring expiry because an index's
    component_scores expiry may not match gex_signals' front expiry; spot is identical
    across expiries within a snapshot, so this is safe.
    """
    if not underlying_symbol or not os.path.exists(GEX_SIGNALS_DB_PATH):
        return None, []
    try:
        with db.read_only(GEX_SIGNALS_DB_PATH, timeout=10.0,
                          row_factory=sqlite3.Row) as conn:
            cur = conn.cursor()

            cur.execute(
                "SELECT spot_price FROM gex_signals WHERE underlying_symbol = ? "
                "ORDER BY timestamp DESC LIMIT 1",
                (underlying_symbol,)
            )
            spot_row = cur.fetchone()
            spot = spot_row['spot_price'] if spot_row else None

            signals = []
            if expiry:
                cur.execute("""
                    SELECT spot_price, strike_price, metric_type, rank, metric_value,
                           distance_pct, distance_absolute, regime,
                           strike_ce_gamma, strike_pe_gamma, strike_ce_oi, strike_pe_oi
                    FROM gex_signals
                    WHERE underlying_symbol = ? AND expiry = ?
                      AND timestamp = (
                          SELECT MAX(timestamp) FROM gex_signals
                          WHERE underlying_symbol = ? AND expiry = ?
                      )
                    ORDER BY
                      CASE metric_type
                        WHEN 'abs_gamma' THEN 1
                        WHEN 'call_wall' THEN 2
                        WHEN 'put_wall'  THEN 3
                        WHEN 'zero_gamma' THEN 4
                        ELSE 9 END,
                      rank ASC
                """, (underlying_symbol, expiry, underlying_symbol, expiry))
                signals = [dict(r) for r in cur.fetchall()]

        return spot, signals
    except sqlite3.OperationalError as e:
        logger.warning("get_detail_gex_bundle(%s, %s): database unavailable — %s",
                       underlying_symbol, expiry, e)
        return None, []
    except Exception:
        logger.exception("get_detail_gex_bundle(%s, %s): unexpected failure",
                         underlying_symbol, expiry)
        return None, []


def get_latest_gex_signals(underlying_symbol, expiry):
    """
    Fetch all latest gamma metric rows for an asset/expiry from gex_signals.

    Returns rows in the new Perfiliev-pipeline schema:
      metric_type ∈ {'abs_gamma','call_wall','put_wall','zero_gamma'},
      rank, strike_price, metric_value, distance_pct, distance_absolute,
      regime, strike_ce_gamma/pe_gamma/ce_oi/pe_oi, spot_price.
    """
    if not os.path.exists(GEX_SIGNALS_DB_PATH):
        return []
    try:
        # conn.close() used to sit INSIDE this try, so any failure between the
        # open and the close leaked the handle — and the bare except below hid
        # that it had happened. db.read_only closes in a finally.
        with db.read_only(GEX_SIGNALS_DB_PATH, timeout=10.0,
                          row_factory=sqlite3.Row) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT spot_price, strike_price, metric_type, rank, metric_value,
                       distance_pct, distance_absolute, regime,
                       strike_ce_gamma, strike_pe_gamma, strike_ce_oi, strike_pe_oi
                FROM gex_signals
                WHERE underlying_symbol = ? AND expiry = ?
                  AND timestamp = (
                      SELECT MAX(timestamp) FROM gex_signals
                      WHERE underlying_symbol = ? AND expiry = ?
                  )
                ORDER BY
                  CASE metric_type
                    WHEN 'abs_gamma' THEN 1
                    WHEN 'call_wall' THEN 2
                    WHEN 'put_wall'  THEN 3
                    WHEN 'zero_gamma' THEN 4
                    ELSE 9 END,
                  rank ASC
            """, (underlying_symbol, expiry, underlying_symbol, expiry))
            rows = [dict(r) for r in cursor.fetchall()]
        return rows
    except sqlite3.OperationalError as e:
        # Expected and transient — locked database, or the file vanishing between
        # the guard above and the open. The GEX card renders empty, as before.
        logger.warning("get_latest_gex_signals(%s, %s): database unavailable — %s",
                       underlying_symbol, expiry, e)
        return []
    except Exception:
        # Anything else is a defect, not a condition. Traceback, not one line.
        logger.exception("get_latest_gex_signals(%s, %s): unexpected failure",
                         underlying_symbol, expiry)
        return []


def get_gex_level_history(underlying_symbol):
    """
    Fetch 14-day time-series of key GEX metrics for the overlay chart.
    No expiry filter — works for both single-expiry stocks and multi-expiry
    indices (where gex_signals stores comma-joined expiry strings).
    Returns R1 abs_gamma, call_wall, put_wall, zero_gamma rows, ordered by
    timestamp ASC. R1 rows carry spot_price and distance_pct for the spot trace.
    """
    if not os.path.exists(GEX_SIGNALS_DB_PATH):
        return []
    try:
        with db.read_only(GEX_SIGNALS_DB_PATH, timeout=10.0,
                          row_factory=sqlite3.Row) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT timestamp, metric_type, rank, strike_price, regime,
                       spot_price, distance_pct
                FROM gex_signals
                WHERE underlying_symbol = ?
                  AND (
                      (metric_type = 'abs_gamma'  AND rank = 1)
                   OR (metric_type = 'call_wall'  AND rank = 1)
                   OR (metric_type = 'put_wall'   AND rank = 1)
                   OR (metric_type = 'zero_gamma' AND rank = 1)
                  )
                  AND timestamp >= ?
                ORDER BY timestamp ASC, metric_type ASC
            """, (underlying_symbol, (datetime.now() - timedelta(days=14)).isoformat()))
            rows = [dict(r) for r in cursor.fetchall()]
        return rows
    except sqlite3.OperationalError as e:
        logger.warning("get_gex_level_history(%s): database unavailable — %s",
                       underlying_symbol, e)
        return []
    except Exception:
        logger.exception("get_gex_level_history(%s): unexpected failure",
                         underlying_symbol)
        return []


# ============================================================================
# alerts_oi.db
# ============================================================================

def get_live_oi_alerts(minutes=30):
    """
    Fetch the most recent OI alert per asset within the last N minutes.
    Returns list of dicts with alert info, ordered by timestamp descending.
    """
    if not os.path.exists(ALERTS_DB_PATH):
        return []
    try:
        return [dict(r) for r in alert_store.get_live_alerts(minutes)]
    except sqlite3.OperationalError as e:
        # Refreshes every 5s. A lock here is hit_trigger_daemon mid-write —
        # transient and expected during a live session.
        logger.warning("get_live_oi_alerts(%s): database unavailable — %s", minutes, e)
        return []
    except Exception:
        logger.exception("get_live_oi_alerts(%s): unexpected failure", minutes)
        return []


def get_asset_recent_alerts(underlying_symbol, expiry, limit=5):
    if not os.path.exists(ALERTS_DB_PATH):
        return []
    try:
        return [dict(r) for r in
                alert_store.get_asset_recent_alerts(underlying_symbol, expiry, limit)]
    except sqlite3.OperationalError as e:
        logger.warning("get_asset_recent_alerts(%s, %s): database unavailable — %s",
                       underlying_symbol, expiry, e)
        return []
    except Exception:
        logger.exception("get_asset_recent_alerts(%s, %s): unexpected failure",
                         underlying_symbol, expiry)
        return []


# ============================================================================
# iv_signals.db
# ============================================================================

def get_latest_iv_signal(underlying_symbol, expiry=None):
    """
    Fetch latest IV analysis signal for an asset from iv_signals.db

    Returns:
        Dict with per-side IV/RV data, or None
    """
    if not os.path.exists(IV_SIGNALS_DB_PATH):
        return None
    try:
        with db.read_only(IV_SIGNALS_DB_PATH, timeout=10.0,
                          row_factory=sqlite3.Row) as conn:
            cursor = conn.cursor()
            # The alert/confidence columns are gone: the calculator stores a
            # per-tier z and the category is rendered here by _iv_alert.
            extra = ', '.join((*iv_rules.rv_columns(), *_iv_z_columns()))
            cursor.execute(f"""
                SELECT call_iv, put_iv, call_option_count, put_option_count,
                       spot_price,
                       {extra},
                       call_vvol_22, call_vvol_90, call_vvol_180, call_vvol_252,
                       put_vvol_22,  put_vvol_90,  put_vvol_180,  put_vvol_252
                FROM iv_signals
                WHERE underlying_symbol = ?
                ORDER BY timestamp DESC LIMIT 1
            """, (underlying_symbol,))
            row = cursor.fetchone()
        return dict(row) if row else None
    except sqlite3.OperationalError as e:
        logger.warning("get_latest_iv_signal(%s): database unavailable — %s",
                       underlying_symbol, e)
        return None
    except Exception:
        logger.exception("get_latest_iv_signal(%s): unexpected failure",
                         underlying_symbol)
        return None


def get_iv_history(underlying_symbol, expiry=None):
    """Fetch per-side IV vs RV time series for an asset

    ⚠ NO LIMIT AND NO DATE FLOOR, deliberately. About 250 rows per asset at steady
    state since 2026-11-16 — one post-close reading a day under 253-day retention
    (it was ~5,000 while IV was computed on every sweep) — of which the default
    2-day viewport shows a handful; the rest is what lets the chart be PANNED back
    through history, since plotly can only show data it was given. Bounding this is
    a product decision about whether panning matters, not a performance fix. Every
    row is a real observation and every plotted point is genuine: nothing here is a
    defect, so do not "fix" it by changing a number.
    """
    if not os.path.exists(IV_SIGNALS_DB_PATH):
        return []
    try:
        with db.read_only(IV_SIGNALS_DB_PATH, timeout=10.0,
                          row_factory=sqlite3.Row) as conn:
            cursor = conn.cursor()
            extra = ', '.join((*iv_rules.rv_columns(), *_iv_z_columns()))
            cursor.execute(f"""
                SELECT timestamp, call_iv, put_iv,
                       {extra},
                       call_vvol_22, call_vvol_90, call_vvol_180, call_vvol_252,
                       put_vvol_22,  put_vvol_90,  put_vvol_180,  put_vvol_252
                FROM iv_signals
                WHERE underlying_symbol = ?
                ORDER BY timestamp ASC
            """, (underlying_symbol,))
            rows = [dict(r) for r in cursor.fetchall()]
        return rows
    except sqlite3.OperationalError as e:
        logger.warning("get_iv_history(%s): database unavailable — %s",
                       underlying_symbol, e)
        return []
    except Exception:
        logger.exception("get_iv_history(%s): unexpected failure", underlying_symbol)
        return []


def get_all_latest_iv_ratios():
    """Fetch latest per-side IV/RV ratios for every asset"""
    if not os.path.exists(IV_SIGNALS_DB_PATH):
        return []
    try:
        with db.read_only(IV_SIGNALS_DB_PATH, timeout=10.0,
                          row_factory=sqlite3.Row) as conn:
            cursor = conn.cursor()
            # No alert columns here at all: the ratio chart colours its bars by
            # the ratio itself, and the alert it used to fetch was written into a
            # dict key that nothing ever read.
            rv_cols = ', '.join(f's.{c}' for c in iv_rules.rv_columns())
            cursor.execute(f"""
                SELECT s.underlying_symbol, s.expiry,
                       s.call_iv, s.put_iv,
                       {rv_cols}
                FROM iv_signals s
                INNER JOIN (
                    SELECT underlying_symbol, MAX(timestamp) as max_ts
                    FROM iv_signals GROUP BY underlying_symbol
                ) latest ON s.underlying_symbol = latest.underlying_symbol
                    AND s.timestamp = latest.max_ts
            """)
            rows = [dict(r) for r in cursor.fetchall()]
        return rows
    except sqlite3.OperationalError as e:
        logger.warning("get_all_latest_iv_ratios: database unavailable — %s", e)
        return []
    except Exception:
        logger.exception("get_all_latest_iv_ratios: unexpected failure")
        return []
