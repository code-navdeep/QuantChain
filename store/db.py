"""
SQLite connection construction — the single definition.

Every database in this system is opened through here. Before this module the
same PRAGMA dance was written out fifteen times across thirteen files, and each
site independently decided its timeout, whether to open read-only, whether to
set `synchronous`, and whether to use a row factory. They did not agree:
timeouts ranged over 30 / 10 / 5 / none, two dashboard readers opened a database
read-WRITE that the documentation says is never written, and `oi.py` opened the
same statistics database two different ways in one file.

WHAT MOVES HERE: connection construction only.
WHAT STAYS PUT:  every query, every guard, every log line, every error message.

That split is deliberate and matches `market.strikes.atm_window_strikes` — the callers keep
their own behaviour, and only the part that must not drift is shared.

---------------------------------------------------------------------------
⚠ `with sqlite3.connect(...)` DOES NOT CLOSE THE CONNECTION
---------------------------------------------------------------------------
sqlite3's own context manager commits or rolls back a TRANSACTION. The
connection stays open. Code written as

    with sqlite3.connect(path) as conn:      # leaks
        ...

leaks a handle on every call. `dashboard.get_latest_scores` did exactly this,
every 30 seconds, on a read-write connection to a database the dashboard is
documented never to write.

`read_only` and `read_write` below close in a `finally`. Use them, or use the
plain constructors and close explicitly. Never `with sqlite3.connect(...)`.
---------------------------------------------------------------------------

TWO FACTS ABOUT PRAGMAS, both load-bearing:

  * `journal_mode = WAL` is PERSISTENT — a property of the database file that
    survives every later connection. Setting it repeatedly is harmless but only
    the first one (at file creation) does anything.
  * `synchronous` is PER-CONNECTION and must be set every time. A connection
    that omits it runs at the slower `FULL` default, which is what `oi.py`'s
    statistics connection was doing.
"""

import logging
import sqlite3
from contextlib import contextmanager
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30.0


def connect_ro(path: str, *, timeout: float = DEFAULT_TIMEOUT,
               row_factory=None) -> sqlite3.Connection:
    """
    Open a database READ-ONLY. The caller must close it.

    RAISES `sqlite3.OperationalError` if the file does not exist. That is the
    point: a plain `sqlite3.connect(path)` silently CREATES an empty database,
    so a reader pointed at a wrong or missing path quietly succeeds and returns
    nothing instead of failing. Read-only opens cannot do that.
    """
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=timeout)
    if row_factory is not None:
        conn.row_factory = row_factory
    return conn


def connect_rw(path: str, *, timeout: float = DEFAULT_TIMEOUT,
               row_factory=None,
               pragmas: Optional[dict] = None) -> sqlite3.Connection:
    """
    Open a database READ-WRITE, creating it if absent. The caller must close it.

    Always sets `journal_mode = WAL` and `synchronous = NORMAL`.

    `pragmas` adds caller-specific settings — `engine.py` uses it for
    `foreign_keys` and `cache_size`, which are genuinely its own tuning and are
    not normalised away. Values are interpolated, not bound: SQLite does not
    accept parameters in a PRAGMA. Callers pass constants, never user input.
    """
    conn = sqlite3.connect(path, timeout=timeout)
    if row_factory is not None:
        conn.row_factory = row_factory
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    for name, value in (pragmas or {}).items():
        conn.execute(f"PRAGMA {name} = {value}")
    return conn


@contextmanager
def read_only(path: str, **kwargs):
    """
    Scoped read-only connection. Closes on exit, including on error.

    Accepts the same keywords as `connect_ro`.
    """
    conn = None
    try:
        conn = connect_ro(path, **kwargs)
        yield conn
    except sqlite3.Error as e:
        logger.error(f"read-only database error on {path}: {e}")
        raise
    finally:
        if conn is not None:
            conn.close()


@contextmanager
def read_write(path: str, **kwargs):
    """
    Scoped read-write connection. Rolls back on a database error, and closes on
    exit either way.

    Accepts the same keywords as `connect_rw`.
    """
    conn = None
    try:
        conn = connect_rw(path, **kwargs)
        yield conn
    except sqlite3.Error as e:
        logger.error(f"read-write database error on {path}: {e}")
        if conn is not None:
            conn.rollback()
        raise
    finally:
        if conn is not None:
            conn.close()
