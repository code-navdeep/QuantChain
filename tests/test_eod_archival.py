"""
What `historical_extractor` archives as "end of day", and what `load_snapshot`
hands back to the calculators.

Both properties fail SILENTLY.

  * **The archived row is the day's LAST snapshot from the 09:15 open onward —
    post-close rows INCLUDED.** Since 2026-11-16 the engine fetches every asset's
    three expiries once a day after the close (~15:30 to ~15:52); those rows are
    the day's last snapshot of each expiry and the back expiries exist on no
    other row that day. `daily_snapshots` keeps exactly ONE timestamp per
    (symbol, expiry, date), so whichever row the gate selects is the only one
    any reader ever sees for that day: a session CEILING here would leave the
    archive, the replay and every backfill with the front expiry alone. The
    ceiling was load-bearing while the IV layer's daily observation selected by
    time block (a 15:30:0x row belongs to no block); that window is time-based
    now. The pre-open side stays gated.

  * **`load_snapshot` must return the quote columns.** `daily_snapshots` has
    always carried `bid_price` / `ask_price`; the SELECT omitted them. A
    backfilled row would then fall back to `last_price` while a live row used the
    mid — two different measurements in one z-history.

Every database here is built under tmp_path. No production database is touched.

Run:  venv/bin/python -m pytest tests/test_eod_archival.py -q
"""
import os
import sqlite3
import sys
from datetime import date

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eod.historical_extractor import HistoricalExtractor  # noqa: E402
from eod.backfill_signals import load_snapshot  # noqa: E402

SYMBOL = 'asset_1_NSE_EQ'
EXPIRY = '2026-09-29'

_OPTIONS_DDL = """
CREATE TABLE options_data (
    timestamp TEXT, symbol TEXT, strike REAL, option_type TEXT, expiry TEXT,
    last_price REAL, bid_price REAL, ask_price REAL, volume INTEGER,
    oi INTEGER, previous_oi INTEGER, daily_oi_change INTEGER, iv REAL,
    delta REAL, gamma REAL, theta REAL, vega REAL,
    underlying_price REAL, underlying_symbol TEXT
)
"""


def _source_db(tmp_path, timestamps):
    """A throwaway options_database.db carrying rows at each given timestamp."""
    path = tmp_path / "options_database.db"
    conn = sqlite3.connect(str(path))
    conn.execute(_OPTIONS_DDL)
    for ts in timestamps:
        for strike in (100.0, 105.0):
            for side in ('CE', 'PE'):
                conn.execute(
                    "INSERT INTO options_data VALUES "
                    "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ts, 'TEST', strike, side, EXPIRY,
                     10.0, 9.5, 10.5, 100, 1000, 900, 100, 20.0,
                     0.5, 0.01, -1.0, 5.0, 102.0, SYMBOL))
    conn.commit()
    conn.close()
    return str(path)


def _archived_timestamps(historical_db):
    conn = sqlite3.connect(historical_db)
    try:
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT timestamp FROM daily_snapshots ORDER BY timestamp")]
    finally:
        conn.close()


# ============================================================================
# ⚠ The gate — a floor at the open, no ceiling
# ============================================================================
def test_extract_today_archives_the_days_LAST_row_post_close_included(tmp_path):
    """
    15:41:07 is the post-close cycle's row and it must WIN over the 15:28:31
    in-session sweep. Under the old session gate it lost, so the archive held an
    intraday reading while the IV layer's observation was the post-close one.

    This is the path eod.py runs after the post-close cycle, so it produces the
    archived rows in practice.
    """
    today = date.today().isoformat()
    src = _source_db(tmp_path, [
        f"{today}T15:12:00.000000",
        f"{today}T15:28:31.000000",     # the last in-session sweep
        f"{today}T15:41:07.000000",     # the post-close full cycle
    ])
    hist = str(tmp_path / "historical.db")

    HistoricalExtractor(source_db=src, historical_db=hist).extract_today()

    assert _archived_timestamps(hist) == [f"{today}T15:41:07.000000"]


def test_extract_all_archives_the_days_LAST_row_post_close_included(tmp_path):
    """The manual-backfill path carries the same gate."""
    today = date.today().isoformat()
    src = _source_db(tmp_path, [
        f"{today}T14:03:11.000000",
        f"{today}T15:21:44.000000",
        f"{today}T15:31:02.000000",
    ])
    hist = str(tmp_path / "historical.db")

    HistoricalExtractor(source_db=src, historical_db=hist).extract_all()

    assert _archived_timestamps(hist) == [f"{today}T15:31:02.000000"]


def test_a_day_whose_ONLY_rows_are_post_close_is_archived(tmp_path):
    """
    ⚠ THE ONE TO KEEP. This is the back expiries' case: since 2026-11-16 they
    are fetched once a day after the close and exist on NO other row that day.
    The test asserting the opposite — "a day with only out-of-session rows
    archives nothing" — stood here until the gate became a floor; a reverted
    ceiling archives nothing for every back expiry, every day, silently.
    """
    today = date.today().isoformat()
    src = _source_db(tmp_path, [f"{today}T15:30:08.000000",
                                f"{today}T15:44:00.000000"])
    hist = str(tmp_path / "historical.db")

    HistoricalExtractor(source_db=src, historical_db=hist).extract_today()

    assert _archived_timestamps(hist) == [f"{today}T15:44:00.000000"]


def test_the_pre_open_side_is_gated_too(tmp_path):
    """
    The gate is a FLOOR: no ceiling, but 09:01 is still refused. Nothing
    collects before 09:15 on purpose, so a pre-open row is a defect to keep out,
    not a snapshot to archive.

    Both fixture rows are pre-open on purpose. An earlier draft used 09:01 and
    09:20, where MAX picks the 09:20 row with or without the gate, so it asserted
    a true fact while discriminating nothing. Verified red by removing the gate.
    """
    today = date.today().isoformat()
    src = _source_db(tmp_path, [f"{today}T09:01:00.000000",
                                f"{today}T09:10:00.000000"])
    hist = str(tmp_path / "historical.db")

    HistoricalExtractor(source_db=src, historical_db=hist).extract_today()

    assert _archived_timestamps(hist) == []


# ============================================================================
# ⚠ load_snapshot returns the quote columns
# ============================================================================
def _historical_db_with_one_row(tmp_path):
    path = tmp_path / "historical.db"
    src = _source_db(tmp_path, [f"{date.today().isoformat()}T15:20:00.000000"])
    HistoricalExtractor(source_db=src, historical_db=str(path)).extract_today()
    return str(path)


def test_load_snapshot_returns_bid_and_ask(tmp_path):
    """
    Driven, not source-inspected: the columns have to survive the round trip
    through daily_snapshots, not merely appear in a SELECT string.
    """
    hist = _historical_db_with_one_row(tmp_path)
    df = load_snapshot(hist, SYMBOL, date.today().isoformat(), EXPIRY)

    assert not df.empty, "fixture produced no archived row"
    for col in ('bid_price', 'ask_price'):
        assert col in df.columns, f"load_snapshot dropped {col}"
    assert df['bid_price'].iloc[0] == pytest.approx(9.5)
    assert df['ask_price'].iloc[0] == pytest.approx(10.5)


def test_load_snapshot_still_returns_what_it_always_did(tmp_path):
    """Adding columns must not have disturbed the existing ones."""
    hist = _historical_db_with_one_row(tmp_path)
    df = load_snapshot(hist, SYMBOL, date.today().isoformat(), EXPIRY)

    for col in ('date', 'timestamp', 'strike', 'option_type', 'last_price',
                'volume', 'oi', 'daily_oi_change', 'iv', 'gamma',
                'underlying_price'):
        assert col in df.columns, f"load_snapshot lost {col}"
