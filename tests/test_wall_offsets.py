"""
Each wall's distance from the price — the "(ATM+2)" beside each wall strike in
the detail panel's Total OI card.

The distance is counted on the snapshot's own strike list: +1 is the first strike
at or above the price, -1 the one below it, and there is no 0. A wall that is not
on the list — a missing wall is stored as strike 0.0 — has no distance (None),
and the card then shows the strike alone.

Two ways this can break, both SILENT, and each test below catches at least one:

  * The calculation is lost. `_calculate_snapshot_scores` sets the four values;
    take that out and the card shows strikes with no distance, with no error.
  * The names are dropped. The scorer keeps only the columns in
    `ALLOWED_SCORE_COLUMNS` and discards everything else without a word, so a
    name missing from that list is a distance computed on every snapshot and
    never stored.

Everything writes to temp files; no production database is read or touched.

Run:  venv/bin/python -m pytest tests/test_wall_offsets.py -q
"""
import os
import sqlite3
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from calc import oi  # noqa: E402
from calc.oi import ComponentCalculator  # noqa: E402
from store import thesis_store  # noqa: E402

SYM = "asset_25_IDX_I"            # Bank Nifty — in assets_select.csv, strike step 100
EXPIRY = "2026-12-29"
TS = "2026-11-25T10:00:00"        # inside the session, so the snapshot is scored
SPOT = 57010.0
STRIKES = [56800.0, 56900.0, 57000.0, 57100.0, 57200.0]
OFFSETS = ('call_1st_offset', 'call_2nd_offset', 'put_1st_offset', 'put_2nd_offset')

# Spot 57,010 on this list: +1 is 57,100 (the first strike at or above the price),
# +2 is 57,200, -1 is 57,000, -2 is 56,900, -3 is 56,800.
RATIOS = {
    'call_ratio': 0.8, 'put_ratio': 0.0,
    'call_highest_strike': 57200.0,        # +2
    'call_second_highest_strike': 57100.0,  # +1
    'put_highest_strike': 56900.0,         # -2
    'put_second_highest_strike': 0.0,      # no second put wall -> no distance
    'call_wall_tied': 0, 'put_wall_tied': 0,
}
EXPECTED = {'call_1st_offset': 2, 'call_2nd_offset': 1,
            'put_1st_offset': -2, 'put_2nd_offset': None}


def _snapshot():
    rows = []
    for s in STRIKES:
        for side in ('CE', 'PE'):
            rows.append({'timestamp': TS, 'strike': s, 'option_type': side,
                         'oi': 1000, 'volume': 10, 'iv': 20.0, 'underlying_price': SPOT})
    return pd.DataFrame(rows)


def _scores(calc, monkeypatch):
    # The same ratios for both snapshots: no wall moved, so no story opens and
    # only the distances are under test.
    monkeypatch.setattr(calc, '_fetch_oi_ratios', lambda *a, **k: dict(RATIOS))
    snap = _snapshot()
    return calc._calculate_snapshot_scores(snap, snap, SYM, EXPIRY)


def test_each_wall_gets_its_distance_from_the_price(tmp_path, monkeypatch):
    """+2, +1, -2 for the three walls on the list; None for the missing one."""
    calc = ComponentCalculator.__new__(ComponentCalculator)   # no database side effects
    calc.asset_metadata = {SYM: {'strike_interval': 100.0, 'exchange': 'NSE'}}
    calc.theses_db = str(tmp_path / "theses.db")
    thesis_store.init_schema(calc.theses_db)

    scores = _scores(calc, monkeypatch)

    assert scores is not None, "an in-session snapshot with ratios must be scored"
    for col, want in EXPECTED.items():
        assert col in scores, f"{col} was not returned — dropped by ALLOWED_SCORE_COLUMNS?"
        assert scores[col] == want, f"{col}: got {scores[col]!r}, expected {want!r}"


def test_the_distances_reach_the_stored_row(tmp_path, monkeypatch):
    """
    End to end: the real calculator, built against temp databases, scores the
    snapshot and STORES it, and the row read back carries the four distances.
    This is the only check that sees both the allowed list and the schema at once.
    """
    source_db = tmp_path / "options_database.db"
    sqlite3.connect(source_db).close()                       # must exist to construct
    calc = ComponentCalculator(source_db=str(source_db),
                               scores_db=str(tmp_path / "component_scores.db"),
                               theses_db=str(tmp_path / "theses.db"))

    calc._store_scores(_scores(calc, monkeypatch))

    con = sqlite3.connect(tmp_path / "component_scores.db")
    row = con.execute(f"SELECT {', '.join(OFFSETS)} FROM component_scores "
                      "WHERE underlying_symbol = ? AND expiry = ? AND timestamp = ?",
                      (SYM, EXPIRY, TS)).fetchone()
    con.close()
    assert row is not None, "no row was stored"
    assert dict(zip(OFFSETS, row)) == EXPECTED


def test_the_four_names_are_in_the_allowed_list_and_the_schema():
    for col in OFFSETS:
        assert col in oi.ALLOWED_SCORE_COLUMNS, f"{col} would be discarded silently"
        assert f"{col}" in oi.scores_schema_sql(), f"{col} has no column in the table"
