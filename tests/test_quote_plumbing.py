"""
Does the quote data actually REACH the quote gate?

`test_iv_extraction.py` covers the gate's arithmetic. This file covers the seam
underneath it — the SELECT that decides what the gate is handed — and that seam
is where the defect lived.

⚠ THE DEFECT THIS EXISTS FOR (fixed 2026-08-27). `iv_calculator._quote_is_usable`
was correct and had NEVER RUN in production. `options_reader.get_latest_snapshot`
— the live path's only snapshot loader, shared by the IV and GEX calculators —
did not SELECT `bid_price` or `ask_price`. So `row.get('bid_price')`
returned None on every contract, the vega branch was skipped, and every row fell
through to the `last_price >= 1.0` floor. Meanwhile the BACKFILL path selected the
quotes explicitly, ran the real gate, and admitted a different set of contracts
into the same z-history.

**Every existing gate test stayed green throughout**, because they all hand the
gate a dict that already contains `bid_price`. A behavioural test that builds its
own row can never catch a column missing from a query. That is the entire reason
this file drives the REAL reader against a REAL (throwaway) database.

`test_a_ruinous_quote_is_rejected_end_to_end` is the one to keep.

Every database here is built under tmp_path. No production database is touched.

Run:  venv/bin/python -m pytest tests/test_quote_plumbing.py -q
"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from market import iv_rules  # noqa: E402
from calc.iv_calculator import IVCalculator  # noqa: E402
from store.options_reader import OptionsReader  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SYMBOL = 'asset_1_NSE_EQ'
EXPIRY = '2026-09-29'
TS = '2026-08-27T15:20:00.000000'
SPOT = 100.0
T_YEARS = 25 / 252.0

# bid 1 / ask 6 on a 100 spot at the CM tenor. Deliberately absurd: it implies
# ~19.9 vol points of uncertainty against a 2.0 threshold, so no rounding or
# approximation argument can put it near the boundary.
RUINOUS = dict(bid=1.0, ask=6.0, last=3.5)


@pytest.fixture
def source_db(tmp_path):
    """A throwaway options_database.db holding one contract."""
    path = str(tmp_path / "options_database.db")
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE options_data (
        underlying_symbol TEXT, expiry TEXT, timestamp TEXT, strike REAL,
        option_type TEXT, last_price REAL, bid_price REAL, ask_price REAL,
        volume INTEGER, oi INTEGER, previous_oi INTEGER, daily_oi_change INTEGER,
        iv REAL, delta REAL, gamma REAL, theta REAL, vega REAL,
        underlying_price REAL)""")
    conn.execute(
        "INSERT INTO options_data VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (SYMBOL, EXPIRY, TS, 100.0, 'CE',
         RUINOUS['last'], RUINOUS['bid'], RUINOUS['ask'],
         10, 900, 800, 100, 30.0, 0.5, 0.01, -1.0, 0.1, SPOT))
    conn.commit()
    conn.close()
    return path


# ============================================================================
# The live path
# ============================================================================
def test_the_live_reader_returns_the_quote_columns(source_db):
    df = OptionsReader(source_db=source_db).get_latest_snapshot(SYMBOL, EXPIRY)

    assert df is not None
    for col in ('bid_price', 'ask_price'):
        assert col in df.columns, (
            f"get_latest_snapshot dropped {col}; the quote gate reads it by name "
            f"and a missing COLUMN is indistinguishable from a missing QUOTE")


def test_a_ruinous_quote_is_rejected_end_to_end(source_db):
    """
    ⚠ THE ONE TO KEEP — and the only test in the suite that would have failed
    while the gate was inert.

    Not a hand-built row: the frame comes out of the real reader, so this fails
    if the SELECT ever stops carrying the quotes, no matter how correct
    `_quote_is_usable` itself remains.
    """
    df = OptionsReader(source_db=source_db).get_latest_snapshot(SYMBOL, EXPIRY)
    row = df.iloc[0]

    dsigma = iv_rules.quote_uncertainty_vol_points(
        RUINOUS['bid'], RUINOUS['ask'], SPOT, T_YEARS)
    assert dsigma > 5 * iv_rules.MAX_QUOTE_VOL_POINTS, (
        "the fixture is no longer absurd — it must fail the gate by a wide "
        "margin so no approximation argument puts it near the boundary")

    calc = IVCalculator.__new__(IVCalculator)      # no __init__: the gate is pure
    assert calc._quote_is_usable(row, SPOT, T_YEARS) is False, (
        "a quote implying ~20 vol points of uncertainty was ADMITTED — the vega "
        "branch is being skipped, which means the row carries no bid/ask")


def test_a_cheap_tight_market_is_admitted_and_a_one_sided_one_is_refused():
    """
    A tight two-sided market on a cheap contract must be ADMITTED — there is no
    price floor on this path. A one-sided quote is REFUSED whatever its last
    trade: the last_price fallback was removed on 2026-11-16.
    """
    assert iv_rules.quote_is_usable(bid=0.55, ask=0.60, spot=SPOT, t_years=T_YEARS) is True
    assert iv_rules.quote_is_usable(bid=0.0, ask=0.60, spot=SPOT, t_years=T_YEARS) is False
    assert iv_rules.quote_is_usable(bid=0.0, ask=0.0, spot=SPOT, t_years=T_YEARS) is False


# ============================================================================
# ⚠ Source-level: no loader may quietly drop them
# ============================================================================
@pytest.mark.parametrize("path, fn", [
    ('store/options_reader.py', 'get_latest_snapshot'),
    ('eod/backfill_signals.py', 'load_snapshot'),
])
def test_every_snapshot_loader_selects_the_quotes(path, fn):
    """
    Source-level on purpose. These columns are read by NOTHING in the files that
    select them — they are consumed downstream — so they look exactly like dead
    weight to anyone tidying a SELECT. Dropping one restores the original defect
    and no behavioural test in this suite would notice, because every other gate
    test builds its own row.

    ⚠ THE DOCSTRING IS STRIPPED FIRST, AND THAT IS LOAD-BEARING. Each of these
    two functions carries a docstring EXPLAINING why the quote columns must
    stay — so it names them. Searching the raw body therefore matched the prose
    and passed even with the columns deleted from the SQL. Caught by running the
    counterfactual: the two behavioural tests above went red and this one stayed
    green, which is the signature of a vacuous assertion.
    """
    text = open(os.path.join(_ROOT, path)).read()
    body = text.split(f"def {fn}(", 1)[1].split("\ndef ", 1)[0]

    head, sep, rest = body.partition('"""')
    code = head + rest.partition('"""')[2] if sep else body

    assert 'SELECT' in code, (
        f"{path}:{fn} has no SELECT outside its docstring — the split is stale")

    for col in ('bid_price', 'ask_price'):
        assert col in code, (
            f"{path}:{fn} no longer selects {col}; the quote gate then refuses "
            f"EVERY contract and no asset gets an IV row, silently")
