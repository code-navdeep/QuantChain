"""
The `gex_signals` column inventory, and the front-month-only contract (2026-11-16).

⚠ THE DEFECT THE INVENTORY EXISTS FOR. These names were written out in FIVE
places: the DDL, the extra-expiry padding, `_signal_base`'s unpack, its dict
keys, and `_write_rows`' `cols`. The fifth fails SILENTLY —

    rows = [tuple(s.get(c) for c in cols) for s in signals]

binds positionally against `cols`, so a column present in the table AND carried
in the signal dict is simply never written. It shipped: when the table still had
extra-expiry slots, `expiry_5` was missing from that list while a six-expiry
cycle was being computed from all six, so the row recorded five.

⚠ FRONT MONTH ONLY SINCE 2026-11-16. GEX no longer sums every collected expiry:
the back expiries arrive once a day after the close, and a metric that switched
definition at that hour would be two metrics under one name. So the slots are
gone, the row records ONE expiry, a live arrival computes only when it is the
asset's front expiry, and a frame carrying two expiries is refused as a
programming error. Each of those is pinned below.

Every database is built under tmp_path. No production database is touched.

Run:  venv/bin/python -m pytest tests/test_gex_columns.py -q
"""
import inspect
import os
import re
import sqlite3
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from calc import gex_calculator as G  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SYMBOL = 'asset_1_NSE_EQ'
TS = '2026-08-27T11:00:00.000000'
SPOT = 1000.0
# Far enough out that `date.today() <= FRONT` holds on any day the suite runs.
FRONT, SECOND, THIRD = '2099-01-27', '2099-02-24', '2099-03-31'


@pytest.fixture
def calc(tmp_path):
    """A GEXCalculator over throwaway databases, schema created."""
    src = str(tmp_path / "options_database.db")
    sqlite3.connect(src).close()          # _ensure_initialized only checks existence
    c = G.GEXCalculator(source_db=src,
                        gex_signals_db=str(tmp_path / "gex_signals.db"))
    c._ensure_initialized()
    return c


def _rows(expiry=None):
    """One asset's chain, liquid enough to survive the filter. `expiry` adds the
    column the BACKFILL path keys on; without it the frame is a LIVE snapshot."""
    out = []
    for strike in (950.0, 1000.0, 1050.0):
        for side in ('CE', 'PE'):
            row = {'timestamp': TS, 'strike': strike, 'option_type': side,
                   'oi': 5000, 'gamma': 0.002, 'underlying_price': SPOT}
            if expiry is not None:
                row['expiry'] = expiry
            out.append(row)
    return out


def _frame(expiries):
    return pd.DataFrame([r for e in expiries for r in _rows(e)])


def _stored(calc):
    with sqlite3.connect(calc.gex_signals_db) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(
            "SELECT * FROM gex_signals WHERE underlying_symbol = ?", (SYMBOL,))]


# ============================================================================
# ⚠ One origin
# ============================================================================
def test_the_ddl_and_the_writer_share_one_list(calc):
    """
    The table's columns, in order, ARE `gex_columns()`. Order matters as much as
    membership: the INSERT binds positionally, so a reordering writes values into
    the wrong columns with nothing raised.
    """
    with sqlite3.connect(calc.gex_signals_db) as conn:
        actual = [r[1] for r in conn.execute("PRAGMA table_info(gex_signals)")]

    assert actual == list(G.gex_columns())


def test_the_table_records_exactly_one_expiry(calc):
    """Front-month only: one `expiry` column, no `expiry_1`…`expiry_5` slots."""
    assert 'expiry' in G.gex_columns()
    assert not any(c.startswith('expiry_') for c in G.gex_columns()), \
        "the extra-expiry slots are back; GEX records one expiry since 2026-11-16"


# ============================================================================
# ⚠ Front month only
# ============================================================================
def test_a_single_expiry_frame_writes_six_rows_recording_that_expiry(calc):
    calc.process_live_snapshot(SYMBOL, FRONT, snapshot=_frame([FRONT]))

    rows = _stored(calc)
    assert len(rows) == 6, "expected 3 abs_gamma + call_wall + put_wall + zero_gamma"
    assert {r['expiry'] for r in rows} == {FRONT}


def test_a_frame_with_two_expiries_is_refused(calc):
    """
    ⚠ THE ONE TO KEEP. Until 2026-11-16 this frame was the normal input and its
    gammas were summed. Now it can only mean a caller still combining expiries —
    the replay, say — and summing them silently would put the whole-book metric
    back under the front-month name. Refused: nothing written.
    """
    calc.process_live_snapshot(SYMBOL, FRONT, snapshot=_frame([FRONT, SECOND]))
    assert _stored(calc) == []


def test_gex_computes_only_on_the_front_expiry(calc, monkeypatch):
    """
    The post-close cycle delivers the back expiries as ordinary arrivals. GEX must
    compute on the front one and skip the rest — a back month's snapshot on its own
    is not a book anyone asked for, and its rows would be filed under that expiry.
    The check: the earliest expiry not yet passed.
    """
    monkeypatch.setattr(calc.reader, 'get_expiry_list',
                        lambda sym: [FRONT, SECOND, THIRD])

    calc.process_live_snapshot(SYMBOL, SECOND, snapshot=pd.DataFrame(_rows()))
    assert _stored(calc) == [], "a back-month arrival wrote GEX rows"

    calc.process_live_snapshot(SYMBOL, FRONT, snapshot=pd.DataFrame(_rows()))
    rows = _stored(calc)
    assert len(rows) == 6
    assert {r['expiry'] for r in rows} == {FRONT}


def test_gex_takes_no_cycle_arguments(calc):
    """No buffer, no delivered count, no sweep role: one snapshot in, six rows out."""
    params = inspect.signature(G.GEXCalculator.process_live_snapshot).parameters
    assert 'expiries_in_cycle' not in params
    assert 'sweep' not in params
    assert not hasattr(calc, '_buffer')


# ============================================================================
# ⚠ Source-level: neither the slots nor the buffer may regrow
# ============================================================================
def test_the_slots_and_the_buffer_do_not_regrow():
    """
    ⚠ DOCSTRINGS AND COMMENTS ARE STRIPPED FIRST, AND THAT IS LOAD-BEARING. The
    module explains at length why the slots and the buffer are gone, and every
    such explanation NAMES them. Searching raw source matches the prose.
    """
    text = open(os.path.join(_ROOT, 'calc', 'gex_calculator.py')).read()
    code = re.sub(r'"""[\s\S]*?"""', '', text)                      # docstrings
    code = '\n'.join(l for l in code.split('\n')
                     if not l.strip().startswith('#'))              # comments

    assert 'def gex_columns' in code, "prose-stripping ate the code — the regex is stale"
    assert 'expiry_1' not in code and 'expiry_{i}' not in code, \
        "the extra-expiry slots are back in the calculator"
    assert 'CycleBuffer' not in code and 'MAX_NUMBER_EXPIRIES' not in code, \
        "GEX is reading the cycle buffer or the configuration bound again"


def test_asset_config_validates_against_the_named_bound():
    """The configuration bound is still the one the validator uses — it just no
    longer sizes any table."""
    src = open(os.path.join(_ROOT, 'config', 'asset_config.py')).read()
    assert 'MAX_NUMBER_EXPIRIES)' in src, \
        "the number_expiries validation no longer references the named bound"
