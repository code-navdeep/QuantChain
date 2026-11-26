"""
The per-tier spread z: the schema that holds it, and the ONE RV every tier is
measured against.

`iv_signals` was the last place in the system that collapsed four lookback tiers
into one. It now stores the z at every tier and stores no alert at all, because
IV/RV fires nothing — OVERPRICED / UNDERPRICED is a rendering of these numbers
produced at display time by `iv_rules.classify`.

`test_every_tier_is_measured_against_the_SAME_rv` is the one to keep, and it
INVERTS what an earlier test pinned. That earlier change moved storage to
per-tier while PRESERVING the tier-matched RV that `TIER_RV_MAP` had always
supplied; the coupling was removed afterwards and on purpose, because pairing
each lookback tier with its own RV column
made the 252 tier measure a 25-trading-day IMPLIED vol against a 252-trading-day
REALIZED one — a different quantity, not a longer view of the same one. After a
shock `rv_252` stays elevated for a year while the short window normalises in
weeks, so two tiers could carry opposite signs at once while presenting as one
signal at four horizons.

The current value is therefore ONE number, fixed at the CM tenor, and the tiers
differ only in how much history judges it.

Every database is built under tmp_path. No production database is touched.

Run:  venv/bin/python -m pytest tests/test_iv_tiers.py -q
"""
import math
import os
import sqlite3
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from calc import iv_calculator  # noqa: E402
from calc.iv_calculator import (IVCalculator, RV_WINDOWS, SPREAD_RV_WINDOW,
                                rv_columns, vvol_columns, z_columns)  # noqa: E402
from analytics.zscore import LOOKBACK_TIERS  # noqa: E402

SYMBOL = 'asset_1_NSE_EQ'

DROPPED = ('call_alert_daily', 'call_confidence_daily',
           'put_alert_daily', 'put_confidence_daily')


@pytest.fixture
def calc(tmp_path):
    c = IVCalculator(source_db=str(tmp_path / "options_database.db"),
                     iv_signals_db=str(tmp_path / "iv_signals.db"),
                     historical_db=str(tmp_path / "historical.db"))
    c._init_iv_signals_database()
    return c


def _table_columns(path):
    conn = sqlite3.connect(path)
    try:
        return [r[1] for r in conn.execute("PRAGMA table_info(iv_signals)")]
    finally:
        conn.close()


# ============================================================================
# The generated column names
# ============================================================================
def test_z_columns_are_generated_from_the_tier_list():
    """
    Never hand-written. At eight names a typo is a column that exists, is
    computed every snapshot, and is never written.
    """
    assert z_columns() == tuple(f'{side}_z_{tier}'
                                for side in ('call', 'put')
                                for tier in LOOKBACK_TIERS)
    assert len(z_columns()) == 2 * len(LOOKBACK_TIERS)


def test_the_ddl_uses_the_generator(calc):
    """The schema and the writer must come from one list, or a column is NULL forever."""
    columns = _table_columns(calc.iv_signals_db)
    for name in z_columns():
        assert name in columns, f"{name} generated but absent from the table"


def test_the_alert_columns_are_GONE(calc):
    """
    ⚠ Dropped, not left in place. IV/RV fires no alerts, so a stored category is
    a rendering frozen at write time — and freezing it means choosing a tier,
    which is exactly what this phase removes.
    """
    columns = _table_columns(calc.iv_signals_db)
    for name in DROPPED:
        assert name not in columns, f"{name} is still in the schema"


def test_the_raw_readings_survive(calc):
    """Removing the categories must not have taken the measurements with them."""
    columns = _table_columns(calc.iv_signals_db)
    for name in ('call_iv', 'put_iv', 'call_option_count', 'put_option_count',
                 *rv_columns(), *vvol_columns()):
        assert name in columns


def test_the_rv_and_vvol_names_are_generated_too():
    """
    ⚠ The 8 z names were generated first, leaving 24 hand-written — 16 VoVol and
    8 RV. Same trap: a typo is a column that exists, is computed every snapshot,
    and is never written.

    Note the two families use DIFFERENT lists on purpose. RV columns follow
    RV_WINDOWS, whose shortest entry is the CM tenor. VoVol columns follow
    LOOKBACK_TIERS, which are depths of HISTORY over the IV series and contain no
    RV at all — so `rv_25` sits beside `call_vvol_22` and both are right.
    """
    assert rv_columns() == tuple(f'rv_{w}' for w in RV_WINDOWS)
    assert 'rv_25' in rv_columns()
    assert 'rv_22' not in rv_columns()

    assert vvol_columns() == tuple(f'{side}_vvol_{tier}'
                                   for side in ('call', 'put')
                                   for tier in LOOKBACK_TIERS)
    assert 'call_vvol_22' in vvol_columns(), (
        "the VoVol suffixes are lookback tiers and must NOT follow the RV rename")


# ============================================================================
# ⚠ No winner is picked
# ============================================================================
def test_the_cascade_names_no_active_tier(calc):
    """
    ⚠ The single-winner block is gone: no active_scale, active_loc, tier_used or
    active_rv_window. Reintroducing any of them puts a choice back at write time
    that belongs to whoever is reading.
    """
    shape = calc._empty_spread_cascade()

    for banned in ('active_scale', 'active_loc', 'tier_used', 'active_rv_window'):
        assert banned not in shape, f"{banned} has come back"

    for tier in LOOKBACK_TIERS:
        assert f'scale_{tier}' in shape
        assert f'loc_{tier}' in shape


def test_the_calculator_classifies_nothing_of_its_own():
    """
    Source-level. A `_classify_alert` here would be a second entry point into the
    classification with no consumer, free to drift from the one the screen uses.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    text = open(os.path.join(root, 'calc', 'iv_calculator.py')).read()
    assert 'def _classify_alert' not in text


# ============================================================================
# ⚠ Each tier against its own RV
# ============================================================================
def _unit_cascade():
    """loc 0 and scale 1 at every tier, so the z IS the spread."""
    c = {}
    for tier in LOOKBACK_TIERS:
        c[f'loc_{tier}'] = 0.0
        c[f'scale_{tier}'] = 1.0
    return c


def test_every_tier_is_measured_against_the_SAME_rv(calc):
    """
    ⚠ THE ONE TO KEEP — and it INVERTS an earlier test.

    That earlier one pinned the opposite, because the change it covered moved
    storage to per-tier while PRESERVING the tier-matched RV that TIER_RV_MAP had
    always supplied. The coupling was removed afterwards and on purpose: pairing
    each lookback tier with its own RV column made
    the 252 tier measure a 25-trading-day IMPLIED vol against a 252-trading-day
    REALIZED one, which is a different quantity rather than a longer view of the
    same one. After a shock rv_252 stays elevated for a year while the short
    window normalises in weeks, so two tiers could carry opposite signs at once
    while presenting as one signal at four horizons.

    So the current value is ONE number and the tiers differ only in how much
    history judge it. Every non-tenor RV here is deliberately absurd: if any of
    them were consulted, the tiers would disagree.
    """
    rv_by_window = {SPREAD_RV_WINDOW: 10.0, 90: 999.0, 180: 0.001, 252: 999.0}
    z = calc._z_by_tier(20.0, rv_by_window, _unit_cascade())

    assert len(set(z.values())) == 1, (
        "the tiers disagree — a per-tier RV is being consulted again")
    for tier in LOOKBACK_TIERS:
        assert z[tier] == pytest.approx(math.log(2.0))


def test_no_tenor_matched_rv_means_no_z_at_ANY_tier(calc):
    """
    The spread is formed once, so a missing tenor RV takes every tier with it.
    The other windows are display-only and cannot stand in.
    """
    z = calc._z_by_tier(20.0, {90: 10.0, 252: 10.0}, _unit_cascade())
    assert all(v is None for v in z.values())


def test_a_tier_with_no_history_gets_no_z(calc):
    """Thin history is the ordinary cold-start case, and it is silent."""
    cascade = _unit_cascade()
    cascade['loc_252'] = None
    cascade['scale_252'] = None

    z = calc._z_by_tier(20.0, {SPREAD_RV_WINDOW: 10.0}, cascade)
    assert z[22] is not None
    assert z[252] is None


def test_no_iv_means_no_z_anywhere(calc):
    z = calc._z_by_tier(None, {SPREAD_RV_WINDOW: 10.0}, _unit_cascade())
    assert all(v is None for v in z.values())


def test_every_tier_is_present_in_the_result(calc):
    """Present-but-None, never absent — a missing key would read as a KeyError."""
    z = calc._z_by_tier(None, {}, _unit_cascade())
    assert set(z) == set(LOOKBACK_TIERS)


# ============================================================================
# The z reaches the table
# ============================================================================
def test_a_stored_row_carries_every_z_column(calc):
    """
    The dict keys and the DDL come from the same generator, so this is really
    asking whether that generator is used on both sides.
    """
    row = {'underlying_symbol': SYMBOL, 'timestamp': '2026-07-01T15:20:00.000000'}
    for i, name in enumerate(z_columns()):
        row[name] = float(i)

    calc._store_signal(row)

    conn = sqlite3.connect(calc.iv_signals_db)
    try:
        cols = ', '.join(z_columns())
        got = conn.execute(f"SELECT {cols} FROM iv_signals").fetchone()
    finally:
        conn.close()

    assert list(got) == [float(i) for i in range(len(z_columns()))]


def test_the_pipeline_populates_the_z_keys():
    """
    Source-level, because driving the whole CM pipeline needs an options
    database, a historical database and a full expiry ladder — and the property
    at risk is narrow: delete the loop that fills the z keys and every column
    silently stays NULL, since _store_signal writes only the keys it is given.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    text = open(os.path.join(root, 'calc', 'iv_calculator.py')).read()
    assert "signal_dict[f'call_z_{tier}']" in text
    assert "signal_dict[f'put_z_{tier}']" in text


def test_storing_an_unknown_column_is_an_ERROR_not_a_silent_drop(calc):
    """
    ⚠ The opposite failure to ALLOWED_SCORE_COLUMNS, and much the better one.
    `_store_signal` builds its INSERT from the dict's own keys, so a name that is
    not in the schema RAISES rather than vanishing. That is what makes the
    generator the single source: a typo cannot become a permanently-NULL column.
    """
    with pytest.raises(sqlite3.Error):
        calc._store_signal({'underlying_symbol': SYMBOL,
                            'timestamp': '2026-07-01T15:20:00.000000',
                            'call_z_999': 1.0})


# ============================================================================
# ⚠ THE PER-TIER DEPTH GATE — `count >= tier`, in TWO implementations
# ============================================================================
#
# `_compute_spread_cascade` and `_compute_vvol_cascade` are each a four-line loop
# over LOOKBACK_TIERS whose only logic is storing a tier when `count >= tier`.
# Both were reached only through `_run_cm_pipeline`, which never asserts WHICH
# tiers fired — so that comparison was executed by the suite and pinned by
# nothing.
#
# It earns its own tests because the same rule was once got wrong elsewhere in
# the system and stayed wrong for the system's whole life: `len(subset) >= 22` —
# a CONSTANT — rather than `>= tier`, so 180, 90 and 22 never executed and every
# reading was scored against whatever history existed, under the 252 label.
#
# ⚠ 100 IS THE ONLY SAMPLE SIZE THAT DISCRIMINATES. Seed more than 252 or fewer
# than 22 and the correct rule and the constant-22 bug agree, so the test passes
# either way and proves nothing. At 100 they diverge: correct gives
# None/None/value/value, the bug gives four values.

_GATE_DAYS = 100
_GATE_AS_OF = '2027-01-01'
_GATE_RV = 15.0


def _seed_daily(calc, n_days):
    """
    `n_days` daily observations, one per date, timestamped 15:20 — inside the
    window both lookbacks sample, which opens at 15:00 and has no ceiling.

    IV VARIES deliberately. A flat series yields a MAD of exactly zero, which is
    a legitimate stored value rather than None, so a constant IV would leave
    these tests asserting presence against a degenerate number.
    """
    col = iv_calculator.SPREAD_RV_COLUMN
    conn = sqlite3.connect(calc.iv_signals_db)
    try:
        for i in range(n_days):
            day = (date(2026, 1, 1) + timedelta(days=i)).isoformat()
            iv = 20.0 + (i % 7)
            conn.execute(
                f"INSERT INTO iv_signals (underlying_symbol, timestamp, "
                f"call_iv, put_iv, {col}) VALUES (?,?,?,?,?)",
                (SYMBOL, f'{day}T15:20:00.000000', iv, iv, _GATE_RV))
        conn.commit()
    finally:
        conn.close()


def test_the_spread_cascade_gates_each_tier_on_its_OWN_depth(calc):
    """
    100 daily observations: the two long tiers must stay empty and the two short
    ones must fill.

    `scale_252 is None` is the assertion that fails against the constant-22 bug,
    which would populate all four. `loc_252` is checked alongside it because the
    two are written together and a half-written tier would be worse than an
    empty one.
    """
    _seed_daily(calc, _GATE_DAYS)

    casc = calc._compute_spread_cascade(SYMBOL, 'CE', as_of_date=_GATE_AS_OF)

    assert casc['scale_252'] is None
    assert casc['loc_252'] is None
    assert casc['scale_180'] is None
    assert casc['loc_180'] is None
    assert casc['scale_90'] is not None
    assert casc['loc_90'] is not None
    assert casc['scale_22'] is not None
    assert casc['loc_22'] is not None


def test_the_vvol_cascade_gates_each_tier_on_its_OWN_depth(calc):
    """
    The same shape for VoVol, which is a SEPARATE function with its own copy of
    the comparison — one test cannot cover both.
    """
    _seed_daily(calc, _GATE_DAYS)

    casc = calc._compute_vvol_cascade(SYMBOL, 'CE', as_of_date=_GATE_AS_OF)

    assert casc[252] is None
    assert casc[180] is None
    assert casc[90] is not None
    assert casc[22] is not None


def test_vvol_counts_CHANGES_while_the_spread_counts_READINGS(calc):
    """
    ⚠ THE TWO GATES ARE OFF BY ONE FROM EACH OTHER, AND THAT IS CORRECT.

    `_compute_spread_stats` returns a count of daily OBSERVATIONS.
    `_compute_vvol` returns a count of daily CHANGES — N readings make N-1.

    So at exactly 90 readings the spread's 90-day tier fires and VoVol's does
    not, and both are right. Anyone "unifying" the two gates breaks whichever
    one they standardise on, and the symptom is a tier that silently activates a
    day early or late — which looks like nothing at all.
    """
    _seed_daily(calc, 90)

    spread = calc._compute_spread_cascade(SYMBOL, 'CE', as_of_date=_GATE_AS_OF)
    vvol = calc._compute_vvol_cascade(SYMBOL, 'CE', as_of_date=_GATE_AS_OF)

    assert spread['scale_90'] is not None, "90 readings is 90 observations"
    assert vvol[90] is None, "90 readings is only 89 changes"
    assert vvol[22] is not None, "but the short tier still has plenty"
