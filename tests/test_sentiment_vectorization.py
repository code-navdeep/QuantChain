#!/usr/bin/env python3
"""
Sentiment-chart vectorization (dashboard.get_historical_snapshots_with_index_scores).

The weighted per-index conviction history was rewritten from a triple-nested Python
loop (bucket x index x asset via .iterrows()) to a pandas merge + groupby. This test
locks in that the vectorized output is identical to the original loop logic on the
real component_scores.db.

CAUTION: the SQL below is a hand-copy of the query inside the function under test.
It silently drifted out of sync once — the production query gained an expiry filter
and expiry-first row ordering, this copy did not, and the test then failed on a
difference in its OWN input rather than in the logic it exists to check. If this
test fails, verify the two queries still match BEFORE suspecting the vectorization.

Imports dashboard.py with dummy auth creds and cwd pinned to the project root so the
module's relative DB paths resolve. Read-only against component_scores.db.

Run:  venv/bin/python tests/test_sentiment_vectorization.py
"""
import os
import sys
import sqlite3
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_ROOT)                     # dashboard resolves "data/..." relative to cwd
sys.path.insert(0, PROJECT_ROOT)
# The two DASHBOARD_USER / DASHBOARD_PASSWORD setdefaults that stood here are
# gone. They existed so importing dashboard.py would not hit its module-level
# sys.exit on missing credentials — the app factory replaced that with a
# DashboardCredentialsError raised inside create_app(), and this file no longer
# imports app at all.

# charts.py OWNS all three functions below; reads.py owns DB_PATH.
from dashboard import charts as D  # noqa: E402
from dashboard import reads as RD  # noqa: E402

# This MUST stay a faithful copy of the query inside
# dashboard.get_historical_snapshots_with_index_scores. It is the input the
# reference loop below is fed; if it selects different rows than the function
# under test reads, the two are answering different questions and the comparison
# is meaningless.
#
# It drifted exactly that way once. Two properties were missed when the
# production query changed, and both matter:
#
#   1. ORDER BY expiry ASC, timestamp DESC  — not timestamp alone. rn=1 must be
#      the FRONT expiry's latest row. Ordering by timestamp picks whichever
#      expiry happened to be written last, so a multi-expiry asset's value hops
#      between expiries from one bucket to the next.
#   2. WHERE ... AND expiry >= ?  — expired contracts are excluded.
#
# Both cutoffs are computed in Python and BOUND, never SQLite's datetime('now'),
# which is UTC while every stored timestamp is IST: the containers run on India
# time and store `YYYY-MM-DDTHH:MM:SS`, and datetime('now') is not only UTC but
# writes a space where the stored values have a `T`, so the two never compare.
SQL = """
WITH bucketed AS (
    SELECT strftime('%Y-%m-%d %H:', timestamp) ||
        printf('%02d', (CAST(strftime('%M', timestamp) AS INTEGER) / 15) * 15) AS bucket,
        underlying_symbol, combined_conviction,
        ROW_NUMBER() OVER (PARTITION BY
            strftime('%Y-%m-%d %H:', timestamp) ||
            printf('%02d', (CAST(strftime('%M', timestamp) AS INTEGER) / 15) * 15),
            underlying_symbol ORDER BY expiry ASC, timestamp DESC) AS rn
    FROM component_scores WHERE timestamp >= ? AND expiry >= ?
)
SELECT bucket, underlying_symbol, combined_conviction FROM bucketed WHERE rn = 1
ORDER BY bucket ASC
"""

INDEX_NAMES = ["NIFTY", "BankNifty", "Midcap", "Sensex"]
COLS = ['nifty_score', 'banknifty_score', 'midcap_score', 'sensex_score']


def _old_loop(df, ai, aw):
    """Original nested-loop reference implementation."""
    out = []
    for bucket, g in df.groupby('bucket', sort=True):
        s = {}
        for idx in INDEX_NAMES:
            tws = tw = 0.0
            for _, row in g.iterrows():
                sym, fs = row['underlying_symbol'], row['combined_conviction']
                if D.asset_belongs_to_index(sym, idx, ai):
                    w = D.get_asset_weight(sym, idx, aw)
                    if w > 0:
                        tws += fs * w
                        tw += w
            s[idx.lower() + '_score'] = tws / tw if tw > 0 else 0.0
        out.append({'timestamp': bucket, **{c: s[c] for c in COLS}})
    return pd.DataFrame(out)


def main():
    # ⚠ GUARD FIRST. `sqlite3.connect` on a missing path CREATES an empty file —
    # the exact behaviour store/db.py's connect_ro refuses, so that a reader
    # pointed at a wrong or absent path cannot silently conjure a database and
    # then report nothing. Without this, running the file after a database wipe
    # left a zero-byte component_scores.db in data/ and then died on
    # "no such table" instead of taking the no-data path a few lines below.
    if not os.path.exists(RD.DB_PATH):
        print(f"SKIP — {RD.DB_PATH} not found (nothing collected yet).")
        return 0

    with sqlite3.connect(RD.DB_PATH) as c:
        df = pd.read_sql_query(SQL, c, params=[
            (datetime.now() - timedelta(days=30)).isoformat(),
            date.today().isoformat(),
        ])
    print(f"SQL rows: {len(df)} | buckets: {df['bucket'].nunique() if len(df) else 0}")

    # The ASSET_* maps moved to dashboard/callbacks.py on 2026-08-29, with the
    # Charts callbacks that are their only consumers. They could not stay on app,
    # which imports callbacks — the dependency would be circular.
    from dashboard import callbacks as DC
    old_df = _old_loop(df, DC.ASSET_INDICES, DC.ASSET_WEIGHTS)
    # Bypass the 30s result cache. It lives beside the function that fills it;
    # app.py deliberately never re-exported it, because two names for one mutable
    # dict is what the split removes. D IS dashboard.charts, so no second alias.
    D._history_cache['data'] = None
    new_df = D.get_historical_snapshots_with_index_scores(DC.ASSET_INDICES, DC.ASSET_WEIGHTS)

    if old_df.empty and (new_df is None or new_df.empty):
        print("SKIP/PASS — both empty (no data in last 30 days).")
        return 0

    old_df = old_df.sort_values('timestamp').reset_index(drop=True)
    new_df = new_df.sort_values('timestamp').reset_index(drop=True)

    same_ts = list(old_df['timestamp']) == list(new_df['timestamp'])
    max_diff = float(np.abs(old_df[COLS].values - new_df[COLS].values).max()) if len(old_df) else 0.0
    print(f"same timestamps: {same_ts} | rows old={len(old_df)} new={len(new_df)} | max |Δ|={max_diff:.3e}")

    ok = same_ts and max_diff < 1e-9
    print("RESULT:", "PASS — vectorized == loop" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
