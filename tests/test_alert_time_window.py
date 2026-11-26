"""
The marquee's time window.

This is a defect frozen into a test. get_live_alerts once filtered with
SQLite's datetime('now', '-30 minutes'). Two things were wrong with that:

  1. SQLite's clock is UTC; every timestamp this system writes is IST.
  2. SQLite formats with a space ('2026-07-29 16:27:26'), the app formats
     with a 'T' ('2026-07-29T15:25:34').

Because 'T' (0x54) sorts above ' ' (0x20), the string comparison stopped
mattering after the date — so every alert from today passed and the marquee
never cleared. Note that fixing only the timezone would NOT have fixed it;
the separator alone is enough to defeat the comparison.

The cutoff is now built in Python, so both sides share one clock and one
format. These tests fail if anyone reintroduces a SQL-side clock.

Run:  venv/bin/pytest tests/test_alert_time_window.py
"""

import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from store import alert_store  # noqa: E402
from market.levels import COMPLETION_FULL, INVALIDATION, SAFE  # noqa: E402


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "alerts.db")
    alert_store.init_schema(path)
    return path


def _emit(db, symbol, minutes_ago, **over):
    """
    Write one alert stamped `minutes_ago` minutes before now, IST-local.

    `expiry` is in the generated dedup_key so two alerts differing ONLY by expiry
    do not collide — without it the second `emit` returns None and the assert
    below fires, which is why the multi-expiry case could not be constructed here
    at all. Override anything via `**over`, including `timestamp` and `dedup_key`.
    """
    ts = (datetime.now() - timedelta(minutes=minutes_ago)).isoformat()
    alert = dict(
        dedup_key=(f"{symbol}:{over.get('expiry', '2026-08-25')}:{minutes_ago}:"
                   f"{over.get('alert_type', COMPLETION_FULL)}"),
        thesis_id=1,
        underlying_symbol=symbol,
        symbol=symbol.split("_")[1],
        expiry="2026-08-25",
        side="call",
        strike=1550.0,
        alert_type=COMPLETION_FULL,
        oi_rank="1st_highest",
        label=SAFE,
        critical_level=1550.30,
        price=1551.00,
        conviction=5.0,
        timestamp=ts,
    )
    alert.update(over)
    assert alert_store.emit(alert, db) is not None
    return ts


def test_alert_inside_window_is_returned(db):
    _emit(db, "asset_1_NSE_EQ", minutes_ago=29)
    assert len(alert_store.get_live_alerts(30, db)) == 1


def test_alert_outside_window_is_excluded(db):
    """The bug: this row used to come back because it shared today's date."""
    _emit(db, "asset_1_NSE_EQ", minutes_ago=31)
    assert alert_store.get_live_alerts(30, db) == []


def test_window_boundary_separates_two_alerts(db):
    """Same day, same asset ordering — only the recent one survives."""
    _emit(db, "asset_1_NSE_EQ", minutes_ago=90)
    _emit(db, "asset_2_NSE_EQ", minutes_ago=5)
    rows = alert_store.get_live_alerts(30, db)
    assert [r["underlying_symbol"] for r in rows] == ["asset_2_NSE_EQ"]


def test_alert_from_this_morning_is_excluded_in_the_evening(db):
    """
    The exact production symptom: a 09:37 alert still showing at 21:47.
    Expressed in minutes so it holds whatever time the suite runs.
    """
    _emit(db, "asset_1_NSE_EQ", minutes_ago=12 * 60)
    assert alert_store.get_live_alerts(30, db) == []


def test_one_row_per_asset_most_recent_wins(db):
    _emit(db, "asset_1_NSE_EQ", minutes_ago=20)
    _emit(db, "asset_1_NSE_EQ", minutes_ago=2, alert_type=INVALIDATION)
    rows = alert_store.get_live_alerts(30, db)
    assert len(rows) == 1
    assert rows[0]["alert_type"] == INVALIDATION


def test_widening_the_window_readmits_an_older_alert(db):
    """Proves the bound is actually read, not a constant."""
    _emit(db, "asset_1_NSE_EQ", minutes_ago=45)
    assert alert_store.get_live_alerts(30, db) == []
    assert len(alert_store.get_live_alerts(60, db)) == 1


# ============================================================================
# ⚠ WHICH alerts the marquee shows — two defects, fixed 2026-08-15
#
# Neither was in this file's coverage, and for two specific reasons: `_emit`
# wrote a single hardcoded expiry, so the multi-expiry case was never
# constructed; and no test ever wrote two alerts sharing a timestamp, so the
# non-unique join key was never exercised. Both defects are invisible from
# reading the query.
# ============================================================================
def test_each_expiry_of_one_asset_gets_its_own_badge(db):
    """
    ⚠ DEFECT A. The query grouped by `underlying_symbol` alone, so all three of
    an asset's expiries collapsed into one group and only the most recently
    alerting one was ever shown.

    That is not an edge case: every asset carries three expiries and
    `hit_trigger_daemon` monitors each separately — its critical-levels map is
    keyed `(asset_id, segment_code, expiry)` for exactly that reason. Measured
    over three days, 144 (asset, hour) windows had more than one expiry alerting.
    """
    _emit(db, "asset_1_NSE_EQ", minutes_ago=5, expiry="2026-08-25")
    _emit(db, "asset_1_NSE_EQ", minutes_ago=3, expiry="2026-09-29")

    rows = alert_store.get_live_alerts(30, db)

    assert len(rows) == 2, "one badge per (asset, expiry), not per asset"
    assert {r["expiry"] for r in rows} == {"2026-08-25", "2026-09-29"}


def test_a_co_timestamped_burst_yields_ONE_badge(db):
    """
    ⚠ DEFECT B. `hit_trigger_daemon._evaluate` computes `now` ONCE before its
    loop and stamps every level it emits in that tick with that identical
    timestamp — so when three levels of one expiry breach together, their alerts
    share a timestamp to the microsecond.

    The old join matched on `(underlying_symbol, timestamp)`, which is therefore
    not unique: every row of the burst satisfied it and the marquee rendered
    three near-identical badges. Measured: 206 (asset, timestamp) pairs shared by
    more than one alert, covering 414 of 1,533 — 27% of the entire alert set.

    `MAX(id)` is unique AND ordered by insertion, so the last-written row of the
    burst wins. Note the daemon's shared `now` is deliberately left alone — those
    levels genuinely breached at one instant.
    """
    shared = (datetime.now() - timedelta(minutes=5)).isoformat()
    for strike in (1550.0, 1600.0, 1650.0):
        _emit(db, "asset_1_NSE_EQ", minutes_ago=5,
              timestamp=shared, strike=strike, dedup_key=f"burst:{strike}")

    rows = alert_store.get_live_alerts(30, db)

    assert len(rows) == 1, "a single tick's burst is one badge, not three"
    assert rows[0]["strike"] == 1650.0, "MAX(id) takes the last row written"


def test_the_two_fixes_compose(db):
    """
    Both defects could occur on one asset at one moment — the case that made the
    marquee simultaneously overstate one expiry and conceal the rest.

    Here the front expiry has a three-level burst while the next expiry alerts
    once. Correct output is two badges, one per expiry — not three from the front
    month with the other invisible.
    """
    shared = (datetime.now() - timedelta(minutes=5)).isoformat()
    for strike in (1550.0, 1600.0, 1650.0):
        _emit(db, "asset_1_NSE_EQ", minutes_ago=5, expiry="2026-08-25",
              timestamp=shared, strike=strike, dedup_key=f"front:{strike}")
    _emit(db, "asset_1_NSE_EQ", minutes_ago=4, expiry="2026-09-29")

    rows = alert_store.get_live_alerts(30, db)

    assert len(rows) == 2
    assert {r["expiry"] for r in rows} == {"2026-08-25", "2026-09-29"}


# ============================================================================
# How a badge reads
# ============================================================================
# HOW a badge reads — the glyph, the compact expiry, the tooltip's punctuation —
# lives in tests/test_alert_presentation.py, alongside the Recent Alerts card and
# the Telegram message. This file answers only WHICH alerts the marquee shows.
