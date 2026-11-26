"""
The IV layer's cycle buffer: what it waits for, and what it ignores.

THE DEFECT. The engine publishes one snapshot_ready per STORED expiry, but the
calculators took their flush condition from the CSV's number_expiries. That value
is a collection INTENT; reading it as a delivery GUARANTEE meant a single
uncollectable expiry left the buffer one arrival short. It then never flushed —
no timeout, no warning — and the next round's re-arrival eviction wiped and
restarted it. GEX and IV went dark for that asset PERMANENTLY, while its Scores
row, walls, conviction and alerts all kept updating normally.

Measured 2026-08-07: Nifty 97 hours and Sensex 190 hours with no GEX row, against
a 0-second lag on all 84 other assets.

⚠ IV ONLY SINCE 2026-11-16. GEX left the buffer that day: it is front-month only
and computes on every front arrival (tests/test_gex_columns.py). The IV layer is
the buffer's one user, and its cycle now arrives once a day, after the close.

⚠ EVERY CASE HERE ASSERTS ITS COUNTERFACTUAL. The fixed behaviour on its own
would pass against the broken code too — a full cycle always flushed. What
distinguishes them is the SHORT cycle, so each test also asserts that the same
arrivals under the CSV rule flush zero times. Revert `expected` to
number_expiries and these go red rather than staying green and meaningless.

Nothing here opens a database: the CM pipeline is monkeypatched away.
"""
import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from calc.iv_calculator import IVCalculator

# BankNifty. asset_id 25 is deliberately the colliding one — BankNifty on IDX_I,
# ADANIENT on NSE_EQ — so the buffer's parse_underlying_symbol + get_asset lookup
# is exercised against a composite key rather than a conveniently unique id.
SYM = 'asset_25_IDX_I'
CONFIGURED = 3                  # number_expiries in the CSV

EXPIRIES = ['2026-08-11', '2026-08-18', '2026-08-25']
CYCLE = EXPIRIES[:CONFIGURED]
SHORT = EXPIRIES[:CONFIGURED - 1]


def _snapshot(expiry):
    rows = []
    for strike in (21900.0, 22000.0, 22100.0, 22200.0):
        for opt in ('CE', 'PE'):
            rows.append({'strike': strike, 'option_type': opt,
                         'oi': 5000, 'iv': 18.0,
                         'underlying_price': 22050.0,
                         'timestamp': '2026-08-07T11:00:00',
                         'expiry': expiry})
    return pd.DataFrame(rows)


def _iv():
    c = IVCalculator()
    c._initialized = True
    c.flushed = []
    # Renamed from _run_cm22_pipeline when the tenor moved 22 -> 25. This
    # monkeypatch is by NAME, so the rename broke it loudly — which is correct: a
    # renamed method must fail here, not be silently missed.
    c._run_cm_pipeline = lambda combined, sym, as_of: c.flushed.append(
        sorted(combined['expiry'].unique()))
    return c


def _drive(calc, expiries, delivered, sweep='full'):
    """
    Feed arrivals one at a time, as oi_daemon does.

    The 'expiry' column is dropped: a snapshot carrying it triggers the BACKFILL
    bypass, which skips the buffer entirely. `sweep` is the message's role;
    'full' is a whole-cycle sweep, 'front' a front-only one.
    """
    for e in expiries:
        calc.process_live_snapshot(SYM, e, snapshot=_snapshot(e).drop(columns=['expiry']),
                                   expiries_in_cycle=delivered, sweep=sweep)


# ============================================================================
# The flush condition
# ============================================================================
def test_a_short_cycle_flushes():
    calc = _iv()
    _drive(calc, SHORT, delivered=len(SHORT))

    assert len(calc.flushed) == 1
    assert len(calc.flushed[0]) == len(SHORT)
    assert calc._buffer.pending_count(SYM) == 0, "buffer not cleared after flushing"


def test_the_SAME_arrivals_stall_when_the_CSV_count_is_expected():
    """
    ⚠ THE COUNTERFACTUAL. Without it the test above passes against broken code.

    Expressed through the parameter, not through a fallback: delivering
    CONFIGURED while only SHORT arrivals appear IS the old rule — expect the
    CSV's number_expiries, receive fewer. It stalls, and the buffer visibly
    holds the arrivals rather than releasing them.

    (Until 2026-08-10 this drove delivered=None and relied on the calculators
    falling back to the CSV count. That fallback was deleted — engine and daemon
    ship in one image, so an absent field means a stale build — and a test that
    depends on a fallback stops testing anything once it goes.)
    """
    calc = _iv()
    _drive(calc, SHORT, delivered=CONFIGURED)

    assert calc.flushed == []
    assert calc._buffer.pending_count(SYM) == len(SHORT), \
        "should be holding the stalled arrivals"


def test_a_message_without_the_count_is_NOT_processed():
    """
    ⚠ No fallback. engine.py publishes expiries_in_cycle and oi_daemon.py
    forwards it; both ship in one image, so an absent field means a stale build.
    Falling back to the CSV count would substitute a collection INTENT for a
    delivery FACT — the confusion that left Nifty 97 hours and Sensex 190 hours
    without a GEX row.

    Nothing is buffered either: a snapshot that cannot be placed in a cycle must
    not sit in the buffer waiting to corrupt the next one.
    """
    calc = _iv()
    _drive(calc, CYCLE, delivered=None)

    assert calc.flushed == []
    assert calc._buffer.pending_count(SYM) == 0


def test_a_front_only_arrival_is_ignored_and_evicts_nothing():
    """
    Since 2026-11-16 the intraday sweeps fetch only the FRONT expiry of an asset,
    and the full cycle arrives once a day after the close. A front-only arrival
    is not part of any cycle: it must not flush a one-expiry "cycle" (no bracket
    to form), must not be buffered, and must not evict a partial cycle left by a
    failed fetch — the next FULL cycle's re-arrival of the front expiry does
    that, as it always has.
    """
    calc = _iv()

    _drive(calc, CYCLE[:1], delivered=1, sweep='front')
    assert calc.flushed == []
    assert calc._buffer.pending_count(SYM) == 0, "a front-only arrival was buffered"

    _drive(calc, SHORT, delivered=CONFIGURED, sweep='full')       # a partial cycle, waiting
    assert calc._buffer.pending_count(SYM) == len(SHORT)
    _drive(calc, CYCLE[:1], delivered=1, sweep='front')           # front-only sweeps pass
    _drive(calc, CYCLE[:1], delivered=1, sweep='front')
    assert calc.flushed == []
    assert calc._buffer.pending_count(SYM) == len(SHORT), "a front-only arrival evicted the cycle"

    _drive(calc, CYCLE, delivered=CONFIGURED, sweep='full')       # the next full cycle completes it
    assert len(calc.flushed) == 1
    assert len(calc.flushed[0]) == CONFIGURED
    assert calc._buffer.pending_count(SYM) == 0


def test_a_message_without_the_sweep_role_is_NOT_processed():
    """
    Same contract as the missing count: engine and daemon ship in one image, so an
    absent role means a stale build, and guessing 'full' would compute cycles out
    of front-only arrivals. Nothing is buffered either.
    """
    calc = _iv()
    _drive(calc, CYCLE, delivered=CONFIGURED, sweep=None)

    assert calc.flushed == []
    assert calc._buffer.pending_count(SYM) == 0


def test_the_stall_is_PERMANENT_not_a_one_round_delay():
    """
    Re-arrival eviction restarts the cycle every round, so it never accumulates
    past the shortfall. Four rounds, still nothing — that is the 190 hours.
    """
    calc = _iv()
    for _ in range(4):
        _drive(calc, SHORT, delivered=CONFIGURED)
    assert calc.flushed == []
    # Still HOLDING arrivals, not skipping them — otherwise "zero flushes" would
    # be trivially true and this would prove nothing.
    assert calc._buffer.pending_count(SYM) == len(SHORT)

    fixed = _iv()
    for _ in range(4):
        _drive(fixed, SHORT, delivered=len(SHORT))
    assert len(fixed.flushed) == 4


def test_a_full_cycle_is_unchanged():
    calc = _iv()
    _drive(calc, CYCLE, delivered=CONFIGURED)

    assert len(calc.flushed) == 1
    assert len(calc.flushed[0]) == CONFIGURED
