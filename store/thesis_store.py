"""
Thesis + shift storage (data/theses.db).

A "thesis" is the directional story the scorer builds by watching an OI wall
move repeatedly in one direction. It is a row with an explicit lifecycle:
opened -> strengthened -> closed.

WRITE DISCIPLINE — three writers touch this DB:
    oi.py (scorer)              INSERTs theses, UPDATEs streak / last_shift_at,
                                INSERTs shifts, and closes a thesis on an
                                opposite-direction shift (reason 'reversed').
    hit_trigger_daemon (alerter) closes a thesis when the predicted move reaches
                                the SAFE wall (reason 'completed').
    eod.run_eod_tasks (15:30)   closes every still-open thesis whose expiry has
                                passed (reason 'expired', 2026-11-14), and prunes
                                closed theses older than 90 trading days.

    So ALL THREE write closed_at / close_reason — always via a single statement
    guarded by `closed_at IS NULL`, so one wins and the others silently no-op. Those columns are disjoint from streak / last_shift_at, and
    nothing ever read-modify-writes a whole row. Keep it that way: concurrent
    access is safe only while every write stays a single guarded statement.

INVARIANT: conviction may only ever be derived from an OPEN thesis. A closed
thesis contributes nothing. get_open_thesis() filters on closed_at IS NULL for
exactly this reason — see the note in oi.py where conviction is computed.
"""

import os
import sqlite3
import logging
from contextlib import contextmanager
from typing import Dict, List, Optional, Tuple

from store import db
from analytics import conviction as _conviction

logger = logging.getLogger(__name__)

DB_PATH = "data/theses.db"

OPEN = None  # closed_at value meaning "still live"

# A thesis ends exactly three ways.
CLOSE_COMPLETED = "completed"   # price reached the SAFE wall — move ran its course
CLOSE_REVERSED = "reversed"     # an opposite-direction shift killed it first
CLOSE_EXPIRED = "expired"       # the contract expired with the story still open (2026-11-14)


@contextmanager
def _connect(db_path: str = DB_PATH):
    """
    Read-write connection to theses.db. db.py owns the settings.

    row_factory is NOT optional here — every query in this module uses keyed
    access (`row['direction']`, `row['streak']`), which fails without it.
    """
    with db.read_write(db_path, row_factory=sqlite3.Row) as conn:
        yield conn


def init_schema(db_path: str = DB_PATH) -> None:
    """Create tables and indexes. Idempotent."""
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    with _connect(db_path) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS theses (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                underlying_symbol TEXT NOT NULL,
                expiry            TEXT NOT NULL,
                side              TEXT NOT NULL,   -- 'call' | 'put'
                direction         TEXT NOT NULL,   -- 'HIGHER' | 'LOWER'
                streak            INTEGER NOT NULL,
                opened_at         TEXT NOT NULL,
                last_shift_at     TEXT NOT NULL,   -- the day {side}_days_since_shift counts from
                closed_at         TEXT,            -- NULL = live
                close_reason      TEXT,            -- 'completed' | 'reversed' | 'expired'
                -- Spot when this STORY began. Set at open/reverse, never by
                -- strengthen — strengthening continues the same story.
                -- NULL means UNKNOWN, which must never suppress an alert (every
                -- thesis predating this column carries NULL).
                spot_at_open      REAL
            );

            -- The database itself guarantees at most ONE live thesis per side.
            -- This is not application logic that can be forgotten.
            CREATE UNIQUE INDEX IF NOT EXISTS idx_theses_one_open
            ON theses(underlying_symbol, expiry, side)
            WHERE closed_at IS NULL;

            CREATE INDEX IF NOT EXISTS idx_theses_lookup
            ON theses(underlying_symbol, expiry, side, closed_at);

            -- Append-only wall-move history. Rows outlive their thesis's
            -- closure, and go only with it: a closed thesis older than 90
            -- trading days is pruned at end of day, its shifts with it.
            CREATE TABLE IF NOT EXISTS shifts (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                thesis_id        INTEGER NOT NULL REFERENCES theses(id),
                timestamp        TEXT NOT NULL,
                old_strike       REAL,
                new_strike       REAL,
                direction        TEXT,
                magnitude        INTEGER,
                shift_type       TEXT,     -- 'PROMOTION' | 'OUTSIDER'
                streak_at_event  INTEGER   -- the signed conviction is ±this
            );

            CREATE INDEX IF NOT EXISTS idx_shifts_thesis
            ON shifts(thesis_id, timestamp DESC);
        """)
        conn.commit()


# ------------------------------------------------------------------ conviction

def conviction_of(thesis_row) -> float:
    """
    Signed conviction for one thesis row, via analytics.conviction.

    None (no live thesis on that side) contributes 0.0 — not "no value". That
    matches oi._get_no_shift_scores, which returns conviction 0.0 while leaving
    days_since_shift NULL, and it is what makes a one-sided story read as half
    its side's conviction.
    """
    if thesis_row is None:
        return 0.0
    return _conviction.conviction(thesis_row['direction'], thesis_row['streak'])


def combined_conviction(open_map: Dict[Tuple[str, str, str], sqlite3.Row],
                        underlying_symbol: str, expiry: str) -> float:
    """
    The instrument's joint view, derived from the OPEN theses themselves.

    `open_map` is a get_all_open() result. Deriving conviction from it — rather
    than reading the copy stored in component_scores — is what keeps conviction
    and thesis identity CONSISTENT BY CONSTRUCTION in the alerter: both come from
    the same rows, read at the same instant.

    They previously came from two stores on two clocks. The scorer writes
    component_scores when a snapshot arrives (minutes); the alerter mutates
    theses the moment a completion fires (instantly). In between, the alerter
    classified price events against a conviction belonging to a thesis that no
    longer existed — 14.9% of alerts were self-contradictory as a result.
    """
    return _conviction.combine(
        conviction_of(open_map.get((underlying_symbol, expiry, 'call'))),
        conviction_of(open_map.get((underlying_symbol, expiry, 'put'))),
    )


# ---------------------------------------------------------------- scorer side

def get_open_thesis(underlying_symbol: str, expiry: str, side: str,
                    db_path: str = DB_PATH) -> Optional[sqlite3.Row]:
    """
    The live thesis for this side, or None.

    Filters closed_at IS NULL. Callers must NOT fall back to "the most recent
    thesis" — a closed thesis is a story that already finished (its move
    completed, or a reversal killed it). Deriving conviction from one would keep
    reporting a confident direction on a move that is already over.
    """
    with _connect(db_path) as conn:
        return conn.execute(
            "SELECT * FROM theses "
            "WHERE underlying_symbol = ? AND expiry = ? AND side = ? "
            "  AND closed_at IS NULL",
            (underlying_symbol, expiry, side),
        ).fetchone()


def get_all_open(db_path: str = DB_PATH) -> Dict[Tuple[str, str, str], sqlite3.Row]:
    """
    Every live thesis, keyed (underlying_symbol, expiry, side).

    Bulk-loaded by the alerter on its level-reload cadence rather than queried
    per tick: it needs a thesis id for every asset/expiry/side on every price
    message, which would be ~500 queries per cycle. Theses only change when a
    wall shifts, so a 10-second refresh is harmless.
    """
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM theses WHERE closed_at IS NULL"
        ).fetchall()
    return {(r["underlying_symbol"], r["expiry"], r["side"]): r for r in rows}


def open_thesis(underlying_symbol: str, expiry: str, side: str,
                direction: str, timestamp: str,
                db_path: str = DB_PATH, spot_at_open: float = None) -> int:
    """
    Start a new thesis at streak 1. Returns its id.

    `spot_at_open` records where price was when this story began, so the alerter
    can tell "the predicted move reached this wall" from "this wall was already
    behind price before the story existed". Optional: omitting it stores NULL,
    which means UNKNOWN and never suppresses an alert.
    """
    with _connect(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO theses (underlying_symbol, expiry, side, direction, "
            "                    streak, opened_at, last_shift_at, spot_at_open) "
            "VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
            (underlying_symbol, expiry, side, direction, timestamp, timestamp,
             spot_at_open),
        )
        conn.commit()
        return cur.lastrowid


def strengthen(thesis_id: int, streak: int, timestamp: str,
               db_path: str = DB_PATH) -> None:
    """Same-direction shift: bump the streak and refresh the shift clock."""
    with _connect(db_path) as conn:
        conn.execute(
            "UPDATE theses SET streak = ?, last_shift_at = ? WHERE id = ?",
            (streak, timestamp, thesis_id),
        )
        conn.commit()


def record_shift(thesis_id: int, timestamp: str, old_strike: float,
                 new_strike: float, direction: str, magnitude: int,
                 shift_type: str, streak_at_event: int,
                 db_path: str = DB_PATH) -> None:
    """
    Append one wall-move fact. Never updated; deleted only with its thesis, by
    the 90-trading-day prune of closed theses.

    `confidence_score` left the row on 2026-11-14 with the curve it recorded:
    the conviction at the event is ±`streak_at_event`, so storing it twice would
    be a second copy of one number.
    """
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO shifts (thesis_id, timestamp, old_strike, new_strike, "
            "                    direction, magnitude, shift_type, "
            "                    streak_at_event) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (thesis_id, timestamp, old_strike, new_strike, direction, magnitude,
             shift_type, streak_at_event),
        )
        conn.commit()


def reverse_thesis(underlying_symbol: str, expiry: str, side: str,
                   old_thesis_id: int, new_direction: str, timestamp: str,
                   db_path: str = DB_PATH, spot_at_open: float = None) -> int:
    """
    Close a thesis as `reversed` and open its replacement — ATOMICALLY.

    An opposite-direction shift ends one story and starts another in the same
    instant. Committing those separately would leave a window where a crash
    stops the side with NO open thesis: conviction silently reads zero with
    nothing to indicate why, and the partial unique index is briefly stressed.
    One transaction makes it all-or-nothing.

    Returns the new thesis id.
    """
    with _connect(db_path) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE theses SET closed_at = ?, close_reason = ? "
                "WHERE id = ? AND closed_at IS NULL",
                (timestamp, CLOSE_REVERSED, old_thesis_id),
            )
            cur = conn.execute(
                "INSERT INTO theses (underlying_symbol, expiry, side, direction, "
                "                    streak, opened_at, last_shift_at, spot_at_open) "
                "VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
                (underlying_symbol, expiry, side, new_direction, timestamp, timestamp,
                 spot_at_open),
            )
            new_id = cur.lastrowid
            conn.commit()
            return new_id
        except Exception:
            conn.rollback()
            raise


# --------------------------------------------------------------- alerter side

def close_thesis(thesis_id: int, reason: str, timestamp: str,
                 db_path: str = DB_PATH) -> bool:
    """
    End a thesis.

    Touches closed_at / close_reason exclusively, in one atomic statement, and
    only if the thesis is still open — so a concurrent scorer UPDATE of
    streak / last_shift_at cannot be lost, and a double-close is a no-op.

    Both processes call this (scorer: `reversed`; alerter: `completed`), which
    is safe precisely because of that guard.

    Returns True if this call actually closed it.
    """
    with _connect(db_path) as conn:
        cur = conn.execute(
            "UPDATE theses SET closed_at = ?, close_reason = ? "
            "WHERE id = ? AND closed_at IS NULL",
            (timestamp, reason, thesis_id),
        )
        conn.commit()
        return cur.rowcount > 0


def close_expired(today: str, timestamp: str, db_path: str = DB_PATH) -> int:
    """
    Close every OPEN thesis whose expiry is before `today` (YYYY-MM-DD), with
    reason `expired`, stamping `closed_at` with `timestamp`. Returns how many.

    Run at EOD (2026-11-14). theses.db is retained across the monthly roll now,
    so without this a story on a contract that has died would stay live for ever
    — counted by the Scores table's Status column, carried in the alerter's open
    map, and contributing its conviction to an instrument that no longer trades.

    `expiry < today`, strictly: a contract trades until 15:30 on its own expiry
    day, so on that day it is still live — the same `>=` rule the engine's
    past-expiry filter applies. The guard `closed_at IS NULL` is the one every closer
    uses; a thesis the scorer or the alerter closed first is left as they left it.
    """
    with _connect(db_path) as conn:
        cur = conn.execute(
            "UPDATE theses SET closed_at = ?, close_reason = ? "
            "WHERE closed_at IS NULL AND expiry < ?",
            (timestamp, CLOSE_EXPIRED, today),
        )
        conn.commit()
        return cur.rowcount


def get_recently_reversed(date: str, db_path: str = DB_PATH) -> List[sqlite3.Row]:
    """
    Theses closed on `date` (YYYY-MM-DD) because their direction reversed.

    The alerter scans this on its level-reload cadence and emits an
    `invalidation` alert for each. Re-scanning is harmless: the alert's dedup
    key is thesis-scoped, so each fires exactly once ever.
    """
    with _connect(db_path) as conn:
        return conn.execute(
            "SELECT * FROM theses "
            "WHERE close_reason = ? AND date(closed_at) = ?",
            (CLOSE_REVERSED, date),
        ).fetchall()


def get_open_theses_for(underlying_symbol: str, expiry: str,
                        db_path: str = DB_PATH) -> List[sqlite3.Row]:
    """
    Both sides' live theses for one asset/expiry.

    Used when a full completion retires the instrument's joint view: BOTH sides
    close, so the caller needs whichever are currently open.
    """
    with _connect(db_path) as conn:
        return conn.execute(
            "SELECT * FROM theses "
            "WHERE underlying_symbol = ? AND expiry = ? AND closed_at IS NULL",
            (underlying_symbol, expiry),
        ).fetchall()


# ------------------------------------------------------------- dashboard side

def get_status_map(db_path: str = DB_PATH) -> Dict[Tuple[str, str], bool]:
    """
    {(underlying_symbol, expiry): True} for every pair with a live thesis on
    either side. One query, replacing a ~500-file JSON scan per refresh.
    """
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT DISTINCT underlying_symbol, expiry FROM theses "
            "WHERE closed_at IS NULL"
        ).fetchall()
    return {(r["underlying_symbol"], r["expiry"]): True for r in rows}


def get_shift_dates_map(date: str, db_path: str = DB_PATH) -> Dict[Tuple[str, str], bool]:
    """
    {(underlying_symbol, expiry): True} for every pair that recorded a shift on
    `date` (YYYY-MM-DD). Drives the Scores table's "Today" column.
    """
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT DISTINCT t.underlying_symbol, t.expiry "
            "FROM shifts s JOIN theses t ON t.id = s.thesis_id "
            "WHERE date(s.timestamp) = ?",
            (date,),
        ).fetchall()
    return {(r["underlying_symbol"], r["expiry"]): True for r in rows}


def get_theses_for(underlying_symbol: str, expiry: str,
                   db_path: str = DB_PATH) -> List[sqlite3.Row]:
    """Full thesis history (open and closed), newest first — History drawer."""
    with _connect(db_path) as conn:
        return conn.execute(
            "SELECT * FROM theses WHERE underlying_symbol = ? AND expiry = ? "
            "ORDER BY opened_at DESC",
            (underlying_symbol, expiry),
        ).fetchall()


def get_shifts_for(underlying_symbol: str, expiry: str,
                   db_path: str = DB_PATH) -> List[sqlite3.Row]:
    """Every recorded wall move for this asset/expiry, newest first."""
    with _connect(db_path) as conn:
        return conn.execute(
            "SELECT s.*, t.side FROM shifts s "
            "JOIN theses t ON t.id = s.thesis_id "
            "WHERE t.underlying_symbol = ? AND t.expiry = ? "
            "ORDER BY s.timestamp DESC",
            (underlying_symbol, expiry),
        ).fetchall()
