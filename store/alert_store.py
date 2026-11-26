"""
Alert storage (data/alerts_oi.db). One table.

Owned exclusively by hit_trigger_daemon.py (the alerter). The scorer never
writes here.

THE DEDUP KEY IS THE WHOLE DESIGN
    Every alert carries an explicit `dedup_key` with a UNIQUE constraint and is
    written with INSERT OR IGNORE. If the row inserted, the alert is new and is
    sent; if it collided, it is a duplicate and nothing happens.

    The key always matches THE LIFETIME OF THE THING BEING REPORTED:

        level alert           : {date}:{symbol}:{expiry}:{side}:{strike}:{type}
        reversal invalidation : x{thesis_id}:invalidation

    Level alerts are DATE-scoped because a breached level is a continuing
    condition — still true tomorrow, so it earns one reminder per day, fired at
    whatever moment price is found at or beyond it. A reversal is a ONE-TIME
    event about one specific thesis, so it stays THESIS-scoped and can only ever
    fire once for that thesis.

    A level alert carries NO thesis_id: the condition it reports belongs to the
    level, not to whichever thesis is open. See make_dedup_key for why that is
    both safe and necessary.

    Keying on the actual STRIKE (not the unstable "wall #1/#2" rank) means a
    wall relocating to a new strike correctly earns a fresh alert.

    Deduplication is entirely this one column. The alerter holds no state
    between ticks and makes no decision about whether an alert is a repeat —
    it emits unconditionally and the constraint answers.
"""

import os
import sqlite3
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from store import db

logger = logging.getLogger(__name__)

DB_PATH = "data/alerts_oi.db"


@contextmanager
def _connect(db_path: str = DB_PATH):
    """
    Read-write connection to alerts_oi.db. db.py owns the settings.

    row_factory is NOT optional here — the read queries return keyed rows to the
    dashboard and the marquee, which access them by column name.
    """
    with db.read_write(db_path, row_factory=sqlite3.Row) as conn:
        yield conn


def init_schema(db_path: str = DB_PATH) -> None:
    """Create the alerts table and its indexes. Idempotent."""
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    with _connect(db_path) as conn:
        conn.executescript("""
            -- strike / critical_level / price / oi_rank / label are NULLABLE:
            -- a reversal `invalidation` is not triggered by price and has no
            -- wall at all. It carries only a side and a thesis.
            CREATE TABLE IF NOT EXISTS alerts (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                dedup_key         TEXT NOT NULL UNIQUE,
                thesis_id         INTEGER,
                underlying_symbol TEXT NOT NULL,
                symbol            TEXT,
                expiry            TEXT NOT NULL,
                side              TEXT NOT NULL,
                strike            REAL,
                alert_type        TEXT NOT NULL,
                oi_rank           TEXT,
                label             TEXT,
                critical_level    REAL,
                price             REAL,
                conviction        REAL,
                timestamp         TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_alerts_time
            ON alerts(timestamp DESC);

            CREATE INDEX IF NOT EXISTS idx_alerts_asset
            ON alerts(underlying_symbol, expiry, timestamp DESC);
        """)
        conn.commit()


def make_dedup_key(date: str, underlying_symbol: str, expiry: str,
                   side: str, strike: float, alert_type: str) -> str:
    """
    Identity of a LEVEL alert — the CONDITION, not the thesis.

    A level alert reports "price is at or beyond this level". That is a property
    of the level and the day; it is not a property of whichever thesis happens to
    be open. So the key is date-scoped and carries no thesis_id.

    WHY NOT thesis_id. It used to be `t{thesis_id}:{date}:{side}:{strike}:{type}`,
    and thesis identity churns constantly — 25% of theses live under a minute. Each
    new id re-armed every still-breached wall, so the same wall alerted up to SIX
    times in one day for a condition that had not changed. 23% of level alerts were
    such repeats.

    Dropping thesis_id does NOT lose the thesis's meaning, because the meaning is
    already here as `alert_type`: if a new thesis flips the interpretation from
    completion_partial to entry_signal, that is a different key and it still fires.
    Only pure identity churn is suppressed.

    WHY asset AND expiry. The old no-thesis form was `d{date}:{side}:{strike}:{type}`
    — no asset, no expiry. Two assets breaching the same strike on the same day
    produced the SAME key, and the second alert was silently dropped. That form
    covered 45% of level alerts, and 90 (date, side, strike) groups were shared by
    up to seven assets in three days. A collision was invisible by construction: the
    loser was never written.

    Strike is formatted to 2dp so 250 and 250.0 can never yield two keys.
    """
    return f"{date}:{underlying_symbol}:{expiry}:{side}:{strike:.2f}:{alert_type}"


def make_reversal_key(thesis_id: int) -> str:
    """
    Identity of a REVERSAL invalidation — thesis-scoped, so it fires once ever.

    Deliberately NOT date-scoped: a thesis is invalidated at one moment and is
    closed forever after. Date-scoping would re-announce a thesis that died on
    Tuesday every morning for the rest of the week.
    """
    return f"x{thesis_id}:invalidation"


def emit(alert: Dict, db_path: str = DB_PATH) -> Optional[int]:
    """
    Record an alert if it is new.

    Returns the new alert id when this call actually inserted it — the caller
    should then notify — or None when it collided with an existing key, meaning
    it is a duplicate and the caller stays silent.
    """
    cols = ("dedup_key", "thesis_id", "underlying_symbol", "symbol", "expiry",
            "side", "strike", "alert_type", "oi_rank", "label",
            "critical_level", "price", "conviction", "timestamp")
    with _connect(db_path) as conn:
        cur = conn.execute(
            f"INSERT OR IGNORE INTO alerts ({','.join(cols)}) "
            f"VALUES ({','.join(['?'] * len(cols))})",
            tuple(alert.get(c) for c in cols),
        )
        conn.commit()
        return cur.lastrowid if cur.rowcount > 0 else None


# --------------------------------------------------------------- dashboard

def get_live_alerts(minutes: int = 30, db_path: str = DB_PATH) -> List[sqlite3.Row]:
    """
    Most recent alert per (asset, EXPIRY) within the last N minutes — the OI marquee.

    The cutoff is computed in Python, never with SQLite's datetime('now'):
    SQLite's clock is UTC and formats with a space, while every timestamp this
    system stores is IST and formats with a 'T'. Comparing the two makes 'T'
    (0x54) outrank ' ' (0x20), so the time is ignored and any row sharing
    today's date passes — the window silently becomes "today".

    > ### ⚠ TWO DEFECTS FIXED 2026-08-15 — do not undo either
    >
    > This grouped by `underlying_symbol` alone and joined on
    > `(underlying_symbol, timestamp)`. The two failed in OPPOSITE directions:
    > it hid alerts that should appear AND duplicated alerts that should appear
    > once. Neither is visible from reading the query.
    >
    > **PER EXPIRY, not per asset.** Every asset carries three expiries and
    > `hit_trigger_daemon` monitors each separately — its critical-levels map is
    > keyed `(asset_id, segment_code, expiry)` for exactly that reason. Grouping
    > by symbol alone collapsed all three into one group, so a multi-expiry asset
    > yielded ONE badge and its other expiries were invisible. Measured over three
    > days: 144 (asset, hour) windows had more than one expiry alerting.
    >
    > **JOIN ON `id`, never on `timestamp`.** `_evaluate` computes `now` ONCE
    > before its loop and stamps every level it emits in that tick with the
    > identical timestamp — so `(underlying_symbol, timestamp)` is not unique, and
    > every row of a co-timestamped burst satisfied the join. Measured: 206
    > (asset, timestamp) pairs shared by more than one alert, covering 414 of
    > 1,533 alerts — 27%. `id` is `INTEGER PRIMARY KEY AUTOINCREMENT`, so it is
    > unique AND ordered by insertion; matching on it alone is sufficient, since
    > it is the primary key.
    >
    > Note the daemon's shared `now` is left ALONE. It is defensible — those
    > levels genuinely breached at one instant — and it is not what needs to
    > change for the marquee to be correct.
    """
    cutoff = (datetime.now() - timedelta(minutes=minutes)).isoformat()
    with _connect(db_path) as conn:
        return conn.execute("""
            SELECT a.* FROM alerts a
            INNER JOIN (
                SELECT MAX(id) AS max_id
                FROM alerts
                WHERE timestamp > ?
                GROUP BY underlying_symbol, expiry
            ) latest
              ON a.id = latest.max_id
            ORDER BY a.timestamp DESC
        """, (cutoff,)).fetchall()


def get_asset_recent_alerts(underlying_symbol: str, expiry: str, limit: int = 5,
                            db_path: str = DB_PATH) -> List[sqlite3.Row]:
    """Last N alerts for one asset/expiry — detail-panel Recent Alerts card."""
    with _connect(db_path) as conn:
        return conn.execute(
            "SELECT * FROM alerts WHERE underlying_symbol = ? AND expiry = ? "
            "ORDER BY timestamp DESC LIMIT ?",
            (underlying_symbol, expiry, limit),
        ).fetchall()


def get_alert_counts(underlying_symbol: str, expiry: str,
                     db_path: str = DB_PATH) -> Dict[Tuple[str, str], int]:
    """
    {(side, oi_rank): count} — "times I was alerted".

    Counted straight from `alerts`, which holds one row per alert actually
    sent. Reversal alerts have no oi_rank and group under None.
    """
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT side, oi_rank, COUNT(*) AS n FROM alerts "
            "WHERE underlying_symbol = ? AND expiry = ? "
            "GROUP BY side, oi_rank",
            (underlying_symbol, expiry),
        ).fetchall()
    return {(r["side"], r["oi_rank"]): r["n"] for r in rows}


def get_alert_dates_map(cutoff_iso: str,
                        db_path: str = DB_PATH) -> Dict[Tuple[str, str], bool]:
    """
    {(underlying_symbol, expiry): True} for every pair alerted at/after cutoff_iso.

    Drives the Scores table's Alerts column — one indexed query for every row,
    rather than ~264 single-asset lookups per refresh. Mirrors
    thesis_store.get_status_map(); absence from the map is the negative case.

    The bound is a plain range so idx_alerts_time applies. Do NOT rewrite this as
    date(timestamp) = ?: wrapping the column in a function prevents the index
    being used, and SQLite's own clock is UTC while every stored timestamp is
    IST — the caller passes an IST boundary.
    """
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT DISTINCT underlying_symbol, expiry FROM alerts "
            "WHERE timestamp >= ?",
            (cutoff_iso,),
        ).fetchall()
    return {(r["underlying_symbol"], r["expiry"]): True for r in rows}


def get_alerts_for(underlying_symbol: str, expiry: str, limit: int = 200,
                   db_path: str = DB_PATH) -> List[sqlite3.Row]:
    """Full alert history for one asset/expiry — History drawer."""
    with _connect(db_path) as conn:
        return conn.execute(
            "SELECT * FROM alerts WHERE underlying_symbol = ? AND expiry = ? "
            "ORDER BY timestamp DESC LIMIT ?",
            (underlying_symbol, expiry, limit),
        ).fetchall()
