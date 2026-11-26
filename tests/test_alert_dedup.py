"""
Alert deduplication — the single mechanism that replaced four hit flags, the
daily reset, the invalidation re-arm and the scorer's reversal reset.

The first test is the production incident, frozen: a level that stayed breached
re-alerted every five seconds all afternoon. If dedup ever regresses, this fails
in milliseconds instead of flooding a phone.

Run:  venv/bin/pytest tests/test_alert_dedup.py
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from store import alert_store  # noqa: E402
from market.levels import COMPLETION_FULL, INVALIDATION, SAFE  # noqa: E402


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "alerts.db")
    alert_store.init_schema(path)
    return path


def _alert(dedup_key, **over):
    base = dict(
        dedup_key=dedup_key,
        thesis_id=42,
        underlying_symbol="asset_2885_NSE_EQ",
        symbol="RELIANCE",
        expiry="2026-08-25",
        side="call",
        strike=1550.0,
        alert_type=COMPLETION_FULL,
        oi_rank="1st_highest",
        label=SAFE,
        critical_level=1550.30,
        price=1551.00,
        conviction=5.0,
        timestamp="2026-07-29T11:04:00",
    )
    base.update(over)
    return base


SYM = "asset_2885_NSE_EQ"
EXP = "2026-08-25"


def _key(day, strike=1550.0, atype=COMPLETION_FULL, symbol=SYM, expiry=EXP):
    return alert_store.make_dedup_key(day, symbol, expiry, "call", strike, atype)


def test_forty_identical_emissions_produce_one_alert(db):
    """THE FLOOD. Price sat beyond the wall; every tick re-emitted."""
    sent = [alert_store.emit(_alert(_key("2026-07-29")), db) for _ in range(40)]
    assert sum(1 for s in sent if s) == 1


def test_same_level_alerts_again_the_next_day(db):
    """A breached level is a continuing condition — one reminder per day."""
    assert alert_store.emit(_alert(_key("2026-07-29")), db)
    assert alert_store.emit(_alert(_key("2026-07-30")), db)


def test_thesis_churn_does_NOT_realert_the_same_level(db):
    """
    INVERTED 2026-08-01. This test previously asserted the opposite — that a new
    thesis at the same level was "a genuinely new event" and earned a fresh alert.

    That assumption was wrong, and measurably so: thesis identity churns
    constantly (25% of theses live under a minute), so each new id re-armed every
    still-breached wall. One wall alerted SIX times in a day; 23% of all level
    alerts were repeats of a condition that had not changed.

    A level alert reports "price is beyond this level" — a property of the level
    and the day, not of whichever thesis happens to be open. The thesis's meaning
    is still honoured, because it is carried by alert_type (see the next test).
    """
    assert alert_store.emit(_alert(_key("2026-07-29"), thesis_id=42), db)
    assert alert_store.emit(_alert(_key("2026-07-29"), thesis_id=57), db) is None


def test_a_changed_meaning_still_alerts(db):
    """
    The counterpart to the test above: identity churn is suppressed, but a change
    in MEANING is not. alert_type is part of the key, so a new thesis that flips
    the interpretation still fires.
    """
    from market.levels import ENTRY_SIGNAL
    assert alert_store.emit(_alert(_key("2026-07-29", atype=COMPLETION_FULL)), db)
    assert alert_store.emit(_alert(_key("2026-07-29", atype=ENTRY_SIGNAL),
                                   alert_type=ENTRY_SIGNAL), db)


def test_different_assets_sharing_a_strike_both_alert(db):
    """
    THE COLLISION, frozen. The old no-thesis key was d{date}:{side}:{strike}:{type}
    — no asset, no expiry — so two assets breaching the same strike on the same day
    produced the SAME key and the second alert was silently dropped. It covered 45%
    of level alerts, and 90 (date, side, strike) groups were shared by up to seven
    assets in three days. The loser was never written, so it was invisible.
    """
    assert alert_store.emit(_alert(_key("2026-07-29", symbol=SYM)), db)
    assert alert_store.emit(_alert(_key("2026-07-29", symbol="asset_1333_NSE_EQ"),
                                   underlying_symbol="asset_1333_NSE_EQ"), db)


def test_same_strike_different_expiry_both_alert(db):
    """Expiry is part of the identity too — every tracked expiry is monitored."""
    assert alert_store.emit(_alert(_key("2026-07-29", expiry=EXP)), db)
    assert alert_store.emit(_alert(_key("2026-07-29", expiry="2026-09-24"),
                                   expiry="2026-09-24"), db)


def test_different_strike_alerts_again(db):
    """
    Keyed on the actual strike, not the unstable wall rank — so a wall that
    relocates earns its own alert instead of being silently suppressed.
    """
    assert alert_store.emit(_alert(_key("2026-07-29", strike=1550.0)), db)
    assert alert_store.emit(_alert(_key("2026-07-29", strike=1560.0), strike=1560.0), db)


def test_different_alert_type_same_level_alerts(db):
    """Partial then full completion on one level are two distinct events."""
    from market.levels import COMPLETION_PARTIAL
    assert alert_store.emit(_alert(_key("2026-07-29", atype=COMPLETION_PARTIAL),
                                   alert_type=COMPLETION_PARTIAL), db)
    assert alert_store.emit(_alert(_key("2026-07-29", atype=COMPLETION_FULL)), db)


def test_strike_formatting_cannot_split_a_key(db):
    """250 and 250.0 must not produce two different keys."""
    assert alert_store.make_dedup_key("2026-07-29", SYM, EXP, "call", 250, COMPLETION_FULL) == \
           alert_store.make_dedup_key("2026-07-29", SYM, EXP, "call", 250.0, COMPLETION_FULL)


def test_level_alert_with_no_thesis_still_deduplicates(db):
    """
    Was `test_no_thesis_key_still_deduplicates`. Its original premise — that a
    NULL thesis_id inside the key would not deduplicate, requiring a second key
    shape — no longer exists: the key never carries a thesis_id, so there is one
    shape and a range entry dedupes exactly like any other level alert.
    """
    sent = [alert_store.emit(_alert(_key("2026-07-29"), thesis_id=None), db)
            for _ in range(10)]
    assert sum(1 for s in sent if s) == 1


def test_reversal_fires_exactly_once_ever(db):
    """
    A reversal is a one-time event, not a continuing condition — it is
    thesis-scoped, so it must NOT re-announce itself each morning.
    """
    key = alert_store.make_reversal_key(42)
    rev = _alert(key, alert_type=INVALIDATION, strike=None, oi_rank=None,
                 label=None, critical_level=None, price=None, conviction=None)
    sent = [alert_store.emit(rev, db) for _ in range(10)]
    assert sum(1 for s in sent if s) == 1


def test_reversal_alert_stores_without_a_strike(db):
    """
    A reversal has no wall and no price. The schema must accept that — a NOT
    NULL strike would make the alert impossible to record at all.
    """
    key = alert_store.make_reversal_key(99)
    rev = _alert(key, thesis_id=99, alert_type=INVALIDATION, strike=None,
                 oi_rank=None, label=None, critical_level=None, price=None,
                 conviction=None)
    assert alert_store.emit(rev, db)
    rows = alert_store.get_asset_recent_alerts("asset_2885_NSE_EQ", "2026-08-25", 10, db)
    assert any(r["alert_type"] == INVALIDATION and r["strike"] is None for r in rows)


def test_alert_counts_are_times_alerted(db):
    """Counts come from alerts — one per alert actually sent, not per touch."""
    for _ in range(40):
        alert_store.emit(_alert(_key("2026-07-29")), db)
    counts = alert_store.get_alert_counts("asset_2885_NSE_EQ", "2026-08-25", db)
    assert counts[("call", "1st_highest")] == 1
