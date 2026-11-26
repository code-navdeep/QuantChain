"""
The 90-trading-day retention that replaced the monthly wipe for three databases
(2026-11-14): component_scores, theses (with their shifts) and alerts.

Until then the nuke scripts deleted all three at the expiry roll. They are kept
now — the History drawer and the 30-day sentiment chart read them — and
bounded instead by a dated prune in eod/cleanup_signal_history.py, driven by the
same trading-day cutoff the signal databases already use.

Every database here is a throwaway under tmp_path. The cutoff is derived from a
five-day historical.db with retention 3, so the third most recent day is the
cutoff and the two earliest days are "old".

Run:  venv/bin/python -m pytest tests/test_retention.py -q
"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from store import thesis_store  # noqa: E402
from eod.cleanup_signal_history import (  # noqa: E402
    cleanup_alerts, cleanup_component_scores, cleanup_theses, get_trading_day_cutoff,
)

DAYS = ['2026-08-03', '2026-08-04', '2026-08-05', '2026-08-06', '2026-08-07']
RETENTION = 3
CUTOFF = '2026-08-05'          # the 3rd most recent day; rows dated BEFORE it go
KEPT = DAYS[2:]                # at or after the cutoff


@pytest.fixture
def historical(tmp_path):
    path = str(tmp_path / 'historical.db')
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE daily_snapshots (date TEXT)")
    conn.executemany("INSERT INTO daily_snapshots VALUES (?)", [(d,) for d in DAYS])
    conn.commit()
    conn.close()
    return path


def _dated_table(path, table, rows):
    conn = sqlite3.connect(path)
    conn.execute(f"CREATE TABLE {table} (timestamp TEXT, underlying_symbol TEXT)")
    conn.executemany(f"INSERT INTO {table} VALUES (?, ?)", rows)
    conn.commit()
    conn.close()


def _dates_left(path, table):
    conn = sqlite3.connect(path)
    try:
        return [r[0] for r in conn.execute(
            f"SELECT date(timestamp) FROM {table} ORDER BY 1")]
    finally:
        conn.close()


def test_the_cutoff_is_the_nth_most_recent_trading_day(historical):
    assert get_trading_day_cutoff(historical, RETENTION) == CUTOFF
    assert get_trading_day_cutoff(historical, len(DAYS)) is None, \
        "too little history prunes nothing"


def test_component_scores_before_the_cutoff_go_and_the_rest_stay(tmp_path, historical):
    path = str(tmp_path / 'component_scores.db')
    _dated_table(path, 'component_scores', [(f'{d}T10:00:00', 'x') for d in DAYS])

    assert cleanup_component_scores(path, historical, RETENTION) == 2
    assert _dates_left(path, 'component_scores') == KEPT


def test_alerts_before_the_cutoff_go_and_the_rest_stay(tmp_path, historical):
    path = str(tmp_path / 'alerts_oi.db')
    _dated_table(path, 'alerts', [(f'{d}T10:00:00', 'x') for d in DAYS])

    assert cleanup_alerts(path, historical, RETENTION) == 2
    assert _dates_left(path, 'alerts') == KEPT


def test_closed_theses_before_the_cutoff_go_with_their_shifts_and_open_ones_never(
        tmp_path, historical):
    """
    ⚠ THE ONE TO KEEP. An open thesis is a live story however old — the alerter's
    open map and the Status column read it — so it is never pruned. A closed one
    goes once its closed_at is older than the cutoff, and its shifts go with it:
    a shift without its thesis is an orphan nothing can join to.
    """
    path = str(tmp_path / 'theses.db')
    thesis_store.init_schema(path)

    def story(sym, opened, closed=None):
        tid = thesis_store.open_thesis(sym, '2026-08-25', 'call', 'HIGHER', opened, path)
        thesis_store.record_shift(tid, opened, 100.0, 105.0, 'HIGHER', 1, 'OUTSIDER', 1, path)
        if closed:
            thesis_store.close_thesis(tid, thesis_store.CLOSE_COMPLETED, closed, path)
        return tid

    old_closed = story('asset_1_NSE_EQ', '2026-07-30T10:00', closed='2026-08-04T11:00')
    recent_closed = story('asset_2_NSE_EQ', '2026-07-30T10:00', closed='2026-08-06T11:00')
    ancient_open = story('asset_3_NSE_EQ', '2026-06-01T10:00')

    assert cleanup_theses(path, historical, RETENTION) == 1

    conn = sqlite3.connect(path)
    try:
        left = {r[0] for r in conn.execute("SELECT id FROM theses")}
        shifts = {r[0] for r in conn.execute("SELECT thesis_id FROM shifts")}
    finally:
        conn.close()
    assert left == {recent_closed, ancient_open}
    assert shifts == {recent_closed, ancient_open}, "the pruned thesis's shifts went with it"


def test_a_missing_database_is_not_an_error(tmp_path, historical):
    missing = str(tmp_path / 'nope.db')
    assert cleanup_component_scores(missing, historical, RETENTION) == 0
    assert cleanup_theses(missing, historical, RETENTION) == 0
    assert cleanup_alerts(missing, historical, RETENTION) == 0
    assert not os.path.exists(missing), "a read-only probe must not create the file"


def test_too_little_history_prunes_nothing(tmp_path, historical):
    path = str(tmp_path / 'component_scores.db')
    _dated_table(path, 'component_scores', [(f'{d}T10:00:00', 'x') for d in DAYS])

    assert cleanup_component_scores(path, historical, len(DAYS)) == 0
    assert _dates_left(path, 'component_scores') == DAYS
