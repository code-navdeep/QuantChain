"""
Thesis lifecycle — open, strengthen, complete, reverse.

Two invariants here fail SILENTLY in production if broken: a second open thesis
on one side, and conviction derived from a closed thesis (which would report a
confident direction forever on a move that already finished, with nothing
crashing and every screen quietly wrong). Both get assertions.

Run:  venv/bin/pytest tests/test_thesis_lifecycle.py
"""

import os
import sys
import sqlite3

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from store import thesis_store  # noqa: E402

SYM = "asset_2885_NSE_EQ"
EXP = "2026-08-25"


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "theses.db")
    thesis_store.init_schema(path)
    return path


def test_open_starts_at_streak_one(db):
    thesis_store.open_thesis(SYM, EXP, "call", "HIGHER", "2026-07-29T10:00", db)
    t = thesis_store.get_open_thesis(SYM, EXP, "call", db)
    assert t["streak"] == 1 and t["direction"] == "HIGHER" and t["closed_at"] is None


def test_strengthen_bumps_streak_and_shift_clock(db):
    tid = thesis_store.open_thesis(SYM, EXP, "call", "HIGHER", "2026-07-29T10:00", db)
    thesis_store.strengthen(tid, 3, "2026-07-29T10:30", db)
    t = thesis_store.get_open_thesis(SYM, EXP, "call", db)
    assert t["streak"] == 3
    assert t["last_shift_at"] == "2026-07-29T10:30"   # drives freshness decay


def test_database_rejects_a_second_open_thesis(db):
    """
    The partial unique index enforces one live thesis per side. This is a
    guarantee, not a convention someone can forget to check.
    """
    thesis_store.open_thesis(SYM, EXP, "call", "HIGHER", "2026-07-29T10:00", db)
    with pytest.raises(sqlite3.IntegrityError):
        thesis_store.open_thesis(SYM, EXP, "call", "LOWER", "2026-07-29T10:05", db)


def test_both_sides_can_be_open_simultaneously(db):
    thesis_store.open_thesis(SYM, EXP, "call", "HIGHER", "2026-07-29T10:00", db)
    thesis_store.open_thesis(SYM, EXP, "put", "LOWER", "2026-07-29T10:00", db)
    assert len(thesis_store.get_open_theses_for(SYM, EXP, db)) == 2


def test_closed_thesis_is_invisible_to_conviction(db):
    """
    INVARIANT: conviction may only ever come from an OPEN thesis. A closed one
    must not be reachable, or the scorer would keep reporting its streak.
    """
    tid = thesis_store.open_thesis(SYM, EXP, "call", "HIGHER", "2026-07-29T10:00", db)
    thesis_store.close_thesis(tid, thesis_store.CLOSE_COMPLETED, "2026-07-29T11:00", db)
    assert thesis_store.get_open_thesis(SYM, EXP, "call", db) is None


def test_completion_closes_both_sides(db):
    """
    A full completion realises the JOINT view, so both sides retire. Closing
    only one would leave combined conviction at (0 + other)/2 — still non-zero —
    and the instrument would never fall through to the no-thesis branch.
    """
    thesis_store.open_thesis(SYM, EXP, "call", "HIGHER", "2026-07-29T10:00", db)
    thesis_store.open_thesis(SYM, EXP, "put", "HIGHER", "2026-07-29T10:00", db)
    for t in thesis_store.get_open_theses_for(SYM, EXP, db):
        thesis_store.close_thesis(t["id"], thesis_store.CLOSE_COMPLETED, "2026-07-29T11:00", db)
    assert thesis_store.get_open_theses_for(SYM, EXP, db) == []


def test_double_close_is_a_no_op(db):
    """Both processes may close; the guard makes the loser silently do nothing."""
    tid = thesis_store.open_thesis(SYM, EXP, "call", "HIGHER", "2026-07-29T10:00", db)
    assert thesis_store.close_thesis(tid, thesis_store.CLOSE_COMPLETED, "2026-07-29T11:00", db)
    assert not thesis_store.close_thesis(tid, thesis_store.CLOSE_REVERSED, "2026-07-29T11:05", db)


def test_reverse_closes_old_and_opens_new_atomically(db):
    old = thesis_store.open_thesis(SYM, EXP, "call", "HIGHER", "2026-07-29T10:00", db)
    thesis_store.strengthen(old, 3, "2026-07-29T10:30", db)
    new = thesis_store.reverse_thesis(SYM, EXP, "call", old, "LOWER", "2026-07-29T11:00", db)

    cur = thesis_store.get_open_thesis(SYM, EXP, "call", db)
    assert cur["id"] == new
    assert cur["direction"] == "LOWER"
    assert cur["streak"] == 1              # a new story starts fresh
    # exactly one open thesis survives the swap
    assert len(thesis_store.get_open_theses_for(SYM, EXP, db)) == 1


def test_reversal_is_discoverable_by_the_alerter(db):
    """The alerter finds these on its reload cadence to emit INVALIDATED."""
    old = thesis_store.open_thesis(SYM, EXP, "call", "HIGHER", "2026-07-29T10:00", db)
    thesis_store.reverse_thesis(SYM, EXP, "call", old, "LOWER", "2026-07-29T11:00", db)
    found = thesis_store.get_recently_reversed("2026-07-29", db)
    assert [t["id"] for t in found] == [old]
    assert found[0]["close_reason"] == thesis_store.CLOSE_REVERSED


def test_completed_theses_are_not_reported_as_reversals(db):
    tid = thesis_store.open_thesis(SYM, EXP, "call", "HIGHER", "2026-07-29T10:00", db)
    thesis_store.close_thesis(tid, thesis_store.CLOSE_COMPLETED, "2026-07-29T11:00", db)
    assert thesis_store.get_recently_reversed("2026-07-29", db) == []


def test_shift_history_survives_closure(db):
    """
    Shifts are append-only and outlive their thesis — the permanent record that
    used to live in the shift_events array.
    """
    tid = thesis_store.open_thesis(SYM, EXP, "call", "HIGHER", "2026-07-29T10:00", db)
    thesis_store.record_shift(tid, "2026-07-29T10:00", 1540.0, 1550.0,
                              "HIGHER", 1, "OUTSIDER", 1, db)
    thesis_store.close_thesis(tid, thesis_store.CLOSE_COMPLETED, "2026-07-29T11:00", db)
    shifts = thesis_store.get_shifts_for(SYM, EXP, db)
    assert len(shifts) == 1 and shifts[0]["new_strike"] == 1550.0


def test_close_expired_closes_only_open_theses_whose_expiry_passed(db):
    """
    The third way a thesis ends (2026-11-14): its contract expired with the
    story still open. Strictly before today — a contract trades until 15:30 on
    its own expiry day, so a thesis expiring TODAY is still live. A thesis the
    alerter already closed keeps its own reason; a live one on a later expiry is
    untouched.
    """
    dead = thesis_store.open_thesis(SYM, "2026-07-28", "call", "HIGHER", "2026-07-20T10:00", db)
    today = thesis_store.open_thesis(SYM, "2026-08-25", "put", "LOWER", "2026-08-20T10:00", db)
    live = thesis_store.open_thesis(SYM, "2026-09-29", "call", "HIGHER", "2026-08-20T10:00", db)
    done = thesis_store.open_thesis("asset_1_NSE_EQ", "2026-07-28", "call", "HIGHER",
                                    "2026-07-20T10:00", db)
    thesis_store.close_thesis(done, thesis_store.CLOSE_COMPLETED, "2026-07-27T14:00", db)

    assert thesis_store.close_expired("2026-08-25", "2026-08-25T15:30:00", db) == 1

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM theses")}
    conn.close()
    assert rows[dead]["close_reason"] == thesis_store.CLOSE_EXPIRED
    assert rows[dead]["closed_at"] == "2026-08-25T15:30:00"
    assert rows[today]["closed_at"] is None, "expiring today is still live until 15:30"
    assert rows[live]["closed_at"] is None
    assert rows[done]["close_reason"] == thesis_store.CLOSE_COMPLETED, \
        "a thesis another closer already ended keeps its reason"
    assert thesis_store.get_open_thesis(SYM, "2026-07-28", "call", db) is None


def test_status_and_today_maps_for_the_dashboard(db):
    tid = thesis_store.open_thesis(SYM, EXP, "call", "HIGHER", "2026-07-29T10:00", db)
    thesis_store.record_shift(tid, "2026-07-29T10:00", 1540.0, 1550.0,
                              "HIGHER", 1, "OUTSIDER", 1, db)
    assert thesis_store.get_status_map(db).get((SYM, EXP)) is True
    assert thesis_store.get_shift_dates_map("2026-07-29", db).get((SYM, EXP)) is True
    assert thesis_store.get_shift_dates_map("2026-07-28", db) == {}
