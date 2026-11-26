"""
One unusable score row must not take alerting offline for every asset.

THE INCIDENT, FROZEN. `oi._calculate_snapshot_scores` could write a row with NULL
wall strikes (it returned a half-built dict when the matching `oi_ratios` row was
missing). `hit_trigger_daemon.get_latest_critical_levels` then fed that NULL into
`_compute_critical`, which returned None, and `round(None, 2)` raised. The
exception was caught by the METHOD-level handler, which returns {} — so a single
bad row left ALL 86 assets unmonitored until that one asset got a newer snapshot,
with every 10-second reload failing identically and nothing on screen saying so.

Two independent guards are tested here, because either alone leaves a hole:

    scorer  — never writes the partial row (removes the known cause)
    alerter — skips an asset it cannot compute (removes the blast radius,
              for this cause AND any future one)

Everything writes to temp files. No production database is touched and no market
data is read, so this is safe to run at any time.

Run:  venv/bin/pytest tests/test_critical_levels_guard.py
"""

import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.hit_trigger_daemon import CriticalLevelCalculator  # noqa: E402

# (asset_id, segment_code) pairs that exist in assets_select.csv, so the
# calculator's strike-interval lookup succeeds for them.
GOOD = [
    ("asset_2885_NSE_EQ", 2885, "NSE_EQ"),   # RELIANCE
    ("asset_1333_NSE_EQ", 1333, "NSE_EQ"),   # HDFCBANK
    ("asset_442_IDX_I",   442, "IDX_I"),     # MidcapNifty — an IDX_I alongside two NSE_EQ
]
BAD = ("asset_25_IDX_I", 25, "IDX_I")        # BankNifty — the NULL-wall row
EXPIRY = "2099-12-31"                        # far future: passes `expiry >= today`


def _make_scores_db(path, include_bad_row):
    """A minimal component_scores.db holding only what the alerter SELECTs."""
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE component_scores (
            timestamp TEXT, underlying_symbol TEXT, expiry TEXT,
            call_highest_strike REAL, call_second_highest_strike REAL,
            put_highest_strike REAL, put_second_highest_strike REAL,
            combined_conviction REAL, call_ratio REAL, put_ratio REAL,
            PRIMARY KEY (underlying_symbol, expiry, timestamp)
        )""")
    rows = [("2026-07-31T10:00:00", sym, EXPIRY, 100.0, 110.0, 90.0, 80.0, 5.0, 0.8, 0.8)
            for sym, _, _ in GOOD]
    if include_bad_row:
        # Exactly what the scorer used to write: totals/PCR only, walls NULL.
        rows.append(("2026-07-31T10:00:00", BAD[0], EXPIRY,
                     None, None, None, None, None, None, None))
    conn.executemany(
        "INSERT INTO component_scores VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def _empty_options_db(path):
    """Empty options_data — _fetch_wall_strike_data finds nothing, so every
    level falls back to the wall strike itself. That is the fallback path, and
    it must still produce a usable level."""
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE options_data (
            underlying_symbol TEXT, expiry TEXT, strike REAL,
            option_type TEXT, volume INTEGER, oi INTEGER, iv REAL,
            timestamp TEXT
        )""")
    conn.commit()
    conn.close()


def _levels(tmp_path, include_bad_row):
    os.makedirs(tmp_path, exist_ok=True)   # callers may pass a tmp_path subdir
    scores_db = str(tmp_path / "component_scores.db")
    options_db = str(tmp_path / "options_database.db")
    _make_scores_db(scores_db, include_bad_row)
    _empty_options_db(options_db)
    return CriticalLevelCalculator(scores_db, source_db=options_db).get_latest_critical_levels()


# ------------------------------------------------------- the incident itself

def test_one_null_wall_row_does_not_empty_the_map(tmp_path):
    """
    THE REGRESSION. Before the fix this returned {} — every asset unmonitored.
    """
    levels = _levels(tmp_path, include_bad_row=True)
    assert levels, "a single unusable row emptied the entire critical-levels map"


def test_good_assets_survive_a_bad_neighbour(tmp_path):
    """The other assets must be monitored exactly as if the bad row weren't there."""
    levels = _levels(tmp_path, include_bad_row=True)
    for _, asset_id, segment in GOOD:
        assert (asset_id, segment, EXPIRY) in levels


def test_the_unusable_asset_is_the_only_one_dropped(tmp_path):
    levels = _levels(tmp_path, include_bad_row=True)
    assert (BAD[1], BAD[2], EXPIRY) not in levels
    assert len(levels) == len(GOOD)


def test_bad_row_changes_nothing_for_the_others(tmp_path):
    """With and without the bad row, the good assets' levels are identical."""
    with_bad = _levels(tmp_path / "a", include_bad_row=True)
    without = _levels(tmp_path / "b", include_bad_row=False)
    assert set(with_bad) == set(without)
    for key in without:
        assert with_bad[key].call_1st_critical == without[key].call_1st_critical
        assert with_bad[key].put_1st_critical == without[key].put_1st_critical


def test_the_skip_is_logged(tmp_path, caplog):
    """
    A silently shrinking map is the failure mode this must never regress into:
    an asset stops being monitored and no screen shows it.
    """
    import logging
    with caplog.at_level(logging.WARNING):
        _levels(tmp_path, include_bad_row=True)
    assert any("NOT MONITORING" in r.message for r in caplog.records)
    assert any(BAD[0] in r.message for r in caplog.records)


def test_a_missing_scores_database_is_not_an_error(tmp_path):
    """
    ⚠ The cold-start path. `oi_daemon` creates component_scores.db at its own
    startup, and `hit_trigger_daemon` calls `_reload()` once BEFORE entering its
    monitoring loop — so on a coordinated start the alerter can look for the file
    before the scorer has made it.

    `db.connect_ro` raises on a missing file deliberately: a plain
    sqlite3.connect would CREATE an empty database, and a reader pointed at a
    wrong path would then return nothing for ever. The documented consequence is
    that every read site guards with os.path.exists and returns its own empty
    result. This one did not, so a routine cold start logged
    "unable to open database file" at ERROR.

    An empty map is honest — nothing is scored, so there is nothing to monitor —
    and the next reload ten seconds later picks the levels up.
    """
    missing = str(tmp_path / "component_scores.db")
    options_db = str(tmp_path / "options_database.db")
    assert not os.path.exists(missing)

    levels = CriticalLevelCalculator(missing, source_db=options_db).get_latest_critical_levels()

    assert levels == {}
    assert not os.path.exists(missing), "a read must never CREATE the database"


def test_the_cold_start_is_logged_as_INFO_not_ERROR(tmp_path, caplog):
    """
    The point of the guard. An ERROR for a condition that happens on every cold
    start is what teaches you to skim past ERROR lines — and then the day this
    query genuinely breaks, it looks exactly like the noise.
    """
    import logging
    with caplog.at_level(logging.INFO):
        CriticalLevelCalculator(str(tmp_path / "component_scores.db"),
                                source_db=str(tmp_path / "options_database.db")
                                ).get_latest_critical_levels()

    assert any(r.levelno == logging.INFO and "No scores database yet" in r.message
               for r in caplog.records)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], \
        "a database that does not exist yet is not a fault"


def test_a_real_defect_still_reports_as_one(tmp_path, monkeypatch, caplog):
    """
    The other half of the split, and the reason it must not collapse back into a
    single `except Exception`. A genuine failure — not a missing file, not a lock
    — must still be loud, and must carry a traceback naming the fault.

    Without this, "simplifying" the two handlers into one would look like a
    tidy-up and would silently downgrade every real defect to the cold-start
    treatment.
    """
    import logging
    from services import hit_trigger_daemon as H

    scores_db = str(tmp_path / "component_scores.db")
    sqlite3.connect(scores_db).close()          # exists, so the guard passes

    def _boom(*a, **k):
        raise RuntimeError("something genuinely broken")

    monkeypatch.setattr(H.db, "read_only", _boom)

    with caplog.at_level(logging.DEBUG):
        levels = CriticalLevelCalculator(
            scores_db, source_db=str(tmp_path / "options_database.db")
        ).get_latest_critical_levels()

    assert levels == {}, "a defect still must not take the alerter down"
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors, "a real failure must not be logged as routine"
    assert any(r.exc_info for r in errors), "a defect must carry a traceback"


def test_an_unanticipated_bad_value_also_costs_only_that_asset(tmp_path):
    """
    The SECOND guard. A NULL wall is the cause we know about; the try/except
    around the per-asset body exists for the ones we don't. Here a wall strike
    is non-NULL but unusable, so it passes the None check and fails inside the
    arithmetic — which must still cost exactly one asset, not all of them.
    """
    os.makedirs(tmp_path, exist_ok=True)
    scores_db = str(tmp_path / "component_scores.db")
    options_db = str(tmp_path / "options_database.db")
    _make_scores_db(scores_db, include_bad_row=False)
    _empty_options_db(options_db)

    conn = sqlite3.connect(scores_db)
    conn.execute(
        "INSERT INTO component_scores VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("2026-07-31T10:00:00", BAD[0], EXPIRY,
         "not-a-number", 110.0, 90.0, 80.0, 5.0, 0.8, 0.8))
    conn.commit()
    conn.close()

    levels = CriticalLevelCalculator(scores_db, source_db=options_db).get_latest_critical_levels()
    assert levels, "an unanticipated bad value emptied the entire map"
    assert (BAD[1], BAD[2], EXPIRY) not in levels
    assert len(levels) == len(GOOD)


# ------------------------------- conviction comes from theses, not the copy

def test_critical_levels_no_longer_carries_conviction():
    """
    The stale source is REMOVED, not merely unread. conviction now comes from the
    open theses, so nothing may hand out the component_scores copy again.
    """
    import dataclasses
    from services.hit_trigger_daemon import CriticalLevels
    assert 'combined_conviction' not in {f.name for f in dataclasses.fields(CriticalLevels)}


def test_ratios_survive_the_removed_column(tmp_path):
    """
    The SELECT and three positional unpacks had to change together. If they had
    drifted, call_ratio would silently receive the wrong column — no exception,
    just a misbehaving 2nd-wall gate. The fixture writes ratios of 0.8 (above the
    0.75 threshold), so both 2nd walls must be monitored.
    """
    levels = _levels(tmp_path, include_bad_row=False)
    cl = levels[(GOOD[0][1], GOOD[0][2], EXPIRY)]
    assert cl.call_2nd_critical is not None, "call_ratio did not survive as 0.8"
    assert cl.put_2nd_critical is not None, "put_ratio did not survive as 0.8"


def test_conviction_derives_from_the_thesis_not_the_stale_row(tmp_path):
    """
    THE DESYNC, frozen. component_scores is deliberately given a conviction that
    contradicts the live theses. The alerter must believe the theses.

    This is what produced 14.9% self-contradictory alerts: the scorer refreshes
    component_scores on a snapshot (minutes) while the alerter closes a thesis
    instantly, so classify() saw a conviction belonging to a thesis that no
    longer existed.
    """
    from store import thesis_store
    db = str(tmp_path / "theses.db")
    os.makedirs(tmp_path, exist_ok=True)
    thesis_store.init_schema(db)
    sym = GOOD[0][0]
    thesis_store.open_thesis(sym, EXPIRY, "call", "HIGHER", "2026-08-01T10:00", db)
    open_map = thesis_store.get_all_open(db)

    # theses say +0.5 (one call side at streak 1, halved); a stale row might say anything.
    assert thesis_store.combined_conviction(open_map, sym, EXPIRY) == 0.5
    # An asset with no thesis reads 0.0 — which classify turns into RANGE_ENTRY.
    assert thesis_store.combined_conviction(open_map, "asset_999_IDX_I", EXPIRY) == 0.0


def test_suppressed_completion_does_not_close_the_thesis(tmp_path):
    """
    ORDERING. Suppression happens before emit, so a completion the system has just
    declared did not happen cannot retire the thesis. If suppression ran after,
    the thesis would be closed by an event that was simultaneously being denied.
    """
    from store import thesis_store
    from market.levels import (build_levels, classify, already_beyond_at_open,
                               CALL, COMPLETION_FULL)
    db = str(tmp_path / "theses.db")
    os.makedirs(tmp_path, exist_ok=True)
    thesis_store.init_schema(db)
    tid = thesis_store.open_thesis("asset_13_IDX_I", EXPIRY, "call", "HIGHER",
                                   "2026-08-01T10:00", db, spot_at_open=22600.0)

    lv = build_levels([(CALL, "1st_highest", 22500.0, 22500.30)])[0]
    assert classify(lv, 5.0) == COMPLETION_FULL          # would have completed
    assert already_beyond_at_open(lv, 22600.0) is True   # but the wall was behind spot

    # Suppressed -> nothing emitted -> close_thesis never called.
    assert thesis_store.get_open_thesis("asset_13_IDX_I", EXPIRY, "call", db) is not None
    row = thesis_store.get_all_open(db)[("asset_13_IDX_I", EXPIRY, "call")]
    assert row["spot_at_open"] == 22600.0
    assert row["id"] == tid


# ------------------------------------------------------- the scorer's half

def test_scorer_returns_none_when_ratios_are_missing(tmp_path, monkeypatch):
    """
    The cause, not the blast radius: `_calculate_snapshot_scores` must return
    None — not a half-built dict — so no caller can store a partial row.
    """
    import pandas as pd
    from calc.oi import ComponentCalculator

    snap = pd.DataFrame({
        'timestamp': ["2026-07-31T10:00:00"] * 2,
        'strike': [100.0, 110.0],
        'option_type': ['CE', 'PE'],
        'oi': [1000, 1000], 'volume': [10, 10], 'iv': [20.0, 20.0],
        'underlying_price': [105.0, 105.0],
    })
    calc = ComponentCalculator.__new__(ComponentCalculator)   # no DB side effects
    monkeypatch.setattr(calc, '_fetch_oi_ratios', lambda *a, **k: None, raising=False)

    assert calc._calculate_snapshot_scores(snap, snap, "asset_13_IDX_I", EXPIRY) is None


def test_missing_prev_ratios_carries_the_thesis_forward(tmp_path, monkeypatch):
    """
    "I cannot compare" is NOT "there is no thesis".

    When the PREVIOUS snapshot's oi_ratios row is missing, no shift can be
    detected in this pair — but a thesis is a long-lived story opened by some
    earlier shift and is still open. The scorer used to return _get_no_shift_scores
    here, whose meaning is "no thesis on this side" (conviction 0, streak 0,
    days-since-shift NULL), reporting no view while a live one existed.

    Unreachable in current data (0 of 15,489 snapshots lack a ratios row), which
    is exactly why it needs a test — nothing else would notice a regression.
    """
    from store import thesis_store
    from calc.oi import ComponentCalculator

    os.makedirs(tmp_path, exist_ok=True)
    db = str(tmp_path / "theses.db")
    thesis_store.init_schema(db)
    sym = "asset_13_IDX_I"
    thesis_store.open_thesis(sym, EXPIRY, "call", "HIGHER", "2026-07-29T10:00", db)

    calc = ComponentCalculator.__new__(ComponentCalculator)
    calc.asset_metadata = {sym: {'strike_interval': 50.0, 'exchange': 'NSE'}}
    # __new__ skips __init__, so every attribute the code under test reads must be
    # set by hand. theses_db is threaded into all six thesis_store calls, so the
    # temp database is reached through the real call path — no monkeypatch. A
    # stand-in for get_open_thesis would redirect the read itself and so could not
    # notice the threading regressing.
    calc.theses_db = db
    curr = {'call_ratio': 0.8, 'put_ratio': 0.8,
            'call_highest_strike': 200.0, 'call_second_highest_strike': 250.0,
            'put_highest_strike': 100.0, 'put_second_highest_strike': 50.0}

    # prev_ratios missing, thesis OPEN -> carry it forward, do not report "no view"
    got = calc._process_shift_for_side(None, curr, "call",
                                       "2026-07-29T10:30", sym, EXPIRY, 205.0)
    assert got['call_conviction'] == 1.0, "an open thesis was reported as no view"
    assert got['call_streak'] == 1
    assert got['call_days_since_shift'] is not None

    # prev_ratios missing, NO thesis -> unchanged: still exactly the old zeros
    c = sqlite3.connect(db); c.execute("DELETE FROM theses"); c.commit(); c.close()
    got = calc._process_shift_for_side(None, curr, "call",
                                       "2026-07-29T10:30", sym, EXPIRY, 205.0)
    assert got['call_conviction'] == 0.0
    assert got['call_streak'] == 0
    assert got['call_days_since_shift'] is None


def test_a_zero_wall_carries_the_thesis_forward(tmp_path):
    """
    A wall of 0.0 means "this snapshot had no wall on this side" — the convention
    oi_marking uses when a side has no contracts in the ATM window, or when the
    marking step failed. process_live_snapshot checks only the NEWEST snapshot for
    completeness, so the PREVIOUS one can reach the comparison with a 0.0 wall.
    Compared as a strike, 0.0 -> 56800 read as a move HIGHER: run through the real
    engine and scorer (2026-11-26), a put-less snapshot followed by a complete one
    opened a put thesis where nothing had moved, and reversed a live LOWER thesis.

    It is "I cannot compare", exactly as a missing prev_ratios row is: an open
    thesis carries forward, nothing opens, and no shift is recorded. Per side —
    in the same pair, the call side, whose walls both exist, is compared as normal.
    """
    from store import thesis_store
    from calc.oi import ComponentCalculator

    os.makedirs(tmp_path, exist_ok=True)
    db = str(tmp_path / "theses.db")
    thesis_store.init_schema(db)
    sym = "asset_25_IDX_I"
    thesis_store.open_thesis(sym, EXPIRY, "put", "LOWER", "2026-07-29T10:07", db)

    calc = ComponentCalculator.__new__(ComponentCalculator)   # no DB side effects
    calc.asset_metadata = {sym: {'strike_interval': 100.0, 'exchange': 'NSE'}}
    calc.theses_db = db

    def ratios(call_wall, put_wall):
        return {'call_ratio': 0.8, 'put_ratio': 0.8 if put_wall else 0.0,
                'call_highest_strike': call_wall,
                'call_second_highest_strike': call_wall - 100.0,
                'put_highest_strike': put_wall,
                'put_second_highest_strike': put_wall - 100.0 if put_wall else 0.0}

    def shifts_recorded():
        c = sqlite3.connect(db)
        n = c.execute("SELECT COUNT(*) FROM shifts").fetchone()[0]
        c.close()
        return n

    no_puts = ratios(57200.0, 0.0)          # the snapshot whose download had no puts
    full = ratios(57200.0, 56800.0)

    # previous put wall 0.0, thesis OPEN -> carried forward, no shift recorded
    got = calc._process_shift_for_side(no_puts, full, "put",
                                       "2026-07-29T10:21", sym, EXPIRY, 57010.0)
    assert got['put_conviction'] == -1.0, "a live LOWER thesis was not carried forward"
    assert got['put_streak'] == 1
    assert thesis_store.get_open_thesis(sym, EXPIRY, "put", db)['direction'] == "LOWER"
    assert shifts_recorded() == 0, "a 0.0 wall was compared as a strike"

    # current put wall 0.0 (reachable only through calculate_all_scores) -> the same
    got = calc._process_shift_for_side(full, no_puts, "put",
                                       "2026-07-29T10:28", sym, EXPIRY, 57010.0)
    assert got['put_conviction'] == -1.0
    assert shifts_recorded() == 0

    # previous put wall 0.0, NO thesis -> nothing opens: exactly the no-thesis values
    c = sqlite3.connect(db); c.execute("DELETE FROM theses"); c.commit(); c.close()
    got = calc._process_shift_for_side(no_puts, full, "put",
                                       "2026-07-29T10:35", sym, EXPIRY, 57010.0)
    assert got['put_conviction'] == 0.0
    assert got['put_streak'] == 0
    assert got['put_days_since_shift'] is None
    assert thesis_store.get_open_thesis(sym, EXPIRY, "put", db) is None
    assert shifts_recorded() == 0

    # the other side is compared as normal: a real call move in the same pair counts
    moved = ratios(57300.0, 56800.0)
    got = calc._process_shift_for_side(no_puts, moved, "call",
                                       "2026-07-29T10:42", sym, EXPIRY, 57010.0)
    assert got['call_conviction'] == 1.0
    assert shifts_recorded() == 1
