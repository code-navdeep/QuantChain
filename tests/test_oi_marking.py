"""
oi_marking.py — the code that decides WHICH STRIKE IS A WALL.

Pins behaviour directly. It cannot be a differential: the PersonalDhanClient
methods this was extracted from were deleted at extraction (verified first —
345 assertions, 0 deviations — but that script can no longer run).

Every expected value here is derived from the stated design or from a frame small
enough to check by hand, never from running the implementation and recording what
it printed.

These functions MUTATE their input in place, so every test passes a copy.
"""
import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from market import oi_marking as M


def chain(strikes, spot, ce_oi=None, pe_oi=None, ce_chg=None, pe_chg=None,
          sym='asset_1_NSE_EQ', exp='2026-07-28', sides=('CE', 'PE')):
    """Minimal frame shaped like options_data."""
    rows = []
    for i, k in enumerate(strikes):
        for ot in sides:
            oi = ce_oi if ot == 'CE' else pe_oi
            chg = ce_chg if ot == 'CE' else pe_chg
            rows.append({
                'timestamp': '2026-07-01T10:00:00',
                'strike': float(k),
                'option_type': ot,
                'expiry': exp,
                'oi': int(oi[i]) if oi is not None else 100,
                'daily_oi_change': int(chg[i]) if chg is not None else 0,
                'underlying_price': float(spot),
                'underlying_symbol': sym,
            })
    return pd.DataFrame(rows)


def marked(df):
    return M.mark_oi_leaders_on_filtered_data(df.copy(deep=True))


def flagged(df, col):
    """The strikes carrying a given marking flag, in frame order."""
    return df[df[col]]['strike'].tolist()


# ------------------------------------------------------------- window
def test_window_returns_twice_the_range_and_brackets_spot():
    """
    2 * strike_range strikes: the bracket pair, plus range-1 further out each way.

    Derived, not recorded. Ladder 100,105,... and spot 152:
        upper bracket = 155  (first strike >= 152)
        lower bracket = 150
        pair          = 150, 155
        + 2 below     = 145, 140
        + 2 above     = 160, 165
        -> 140,145,150,155,160,165   — six strikes, 2 x 3
    """
    df = chain([100 + 5 * i for i in range(40)], 152.0)
    out = M.filter_strikes_for_oi_processing(df.copy(deep=True), strike_range=3)
    assert sorted(out['strike'].unique()) == [140.0, 145.0, 150.0, 155.0, 160.0, 165.0]


def test_window_anchors_on_the_UPPER_bracket_when_spot_sits_on_a_strike():
    """`>=` means a strike equal to spot IS the anchor, not the one above it."""
    df = chain([100 + 5 * i for i in range(40)], 150.0)
    out = M.filter_strikes_for_oi_processing(df.copy(deep=True), strike_range=2)
    assert sorted(out['strike'].unique()) == [140.0, 145.0, 150.0, 155.0]


def test_a_ladder_shorter_than_the_window_is_returned_whole():
    df = chain([100, 105, 110], 106.0)
    out = M.filter_strikes_for_oi_processing(df.copy(deep=True), strike_range=20)
    assert sorted(out['strike'].unique()) == [100.0, 105.0, 110.0]


def test_unusable_spot_returns_the_FULL_frame_not_an_empty_one():
    """
    A bad spot must not silently shrink the chain to nothing — that would leave
    the scorer with no walls at all. It returns everything and warns.
    """
    for bad in (0.0, -5.0):
        df = chain([100 + 5 * i for i in range(30)], bad)
        out = M.filter_strikes_for_oi_processing(df.copy(deep=True), strike_range=5)
        assert len(out) == len(df)


def test_empty_frame_passes_through():
    df = chain([100], 100.0).iloc[0:0]
    assert M.filter_strikes_for_oi_processing(df.copy(deep=True), 20).empty


# -------------------------------------------------------------- marking
def test_marks_the_two_largest_per_side_independently():
    df = chain([100, 105, 110, 115],
               spot=107.0,
               ce_oi=[10, 900, 50, 400],      # CE: 105 largest, 115 second
               pe_oi=[700, 20, 800, 30])      # PE: 110 largest, 100 second
    out = marked(df)
    assert flagged(out, 'is_highest_call_oi') == [105.0]
    assert flagged(out, 'is_second_highest_call_oi') == [115.0]
    assert flagged(out, 'is_highest_put_oi') == [110.0]
    assert flagged(out, 'is_second_highest_put_oi') == [100.0]


def test_highest_oi_CHANGE_is_a_separate_flag_from_highest_oi():
    """A wall and the fastest-growing strike need not be the same strike."""
    df = chain([100, 105, 110],
               spot=104.0,
               ce_oi=[900, 10, 20],           # wall at 100
               ce_chg=[1, 2, 99])             # fastest growth at 110
    out = marked(df)
    assert flagged(out, 'is_highest_call_oi') == [100.0]
    assert flagged(out, 'is_highest_call_oi_change') == [110.0]


def test_a_single_strike_gets_a_first_wall_but_no_second():
    df = chain([100], spot=100.0)
    out = marked(df)
    assert flagged(out, 'is_highest_call_oi') == [100.0]
    assert flagged(out, 'is_second_highest_call_oi') == []
    assert flagged(out, 'is_highest_put_oi') == [100.0]
    assert flagged(out, 'is_second_highest_put_oi') == []


def test_a_side_that_is_absent_gets_no_marks_at_all():
    df = chain([100, 105, 110], spot=104.0, sides=('CE',))
    out = marked(df)
    assert flagged(out, 'is_highest_call_oi') == [100.0]      # all OI equal -> lowest strike
    assert flagged(out, 'is_highest_put_oi') == []
    assert flagged(out, 'is_second_highest_put_oi') == []


# ------------------------------------------------------ the incumbency rule
def prior(sym='asset_1_NSE_EQ', exp='2026-07-28', **walls):
    """The incumbency hint as engine.collect_asset supplies it."""
    return {(sym, exp): walls}


def test_a_tie_with_NO_incumbent_goes_to_the_LOWEST_strike():
    """
    Every OI identical and no previous snapshot: rank 1 is the lowest strike and
    rank 2 the next-lowest — a property of the LADDER. The frame is handed over
    in REVERSED order so that "lowest" and "first in frame" disagree.

    Until 2026-11-14 this was pandas' nlargest, which keeps first occurrences —
    the broker's row order deciding which strike is the wall, so an exact tie
    could swap the wall between snapshots with nothing traded, and every swap
    read as a shift.
    """
    df = chain([115, 110, 105, 100], spot=107.0,
               ce_oi=[500] * 4, pe_oi=[500] * 4)
    out = marked(df)
    assert flagged(out, 'is_highest_call_oi') == [100.0]
    assert flagged(out, 'is_second_highest_call_oi') == [105.0]
    assert flagged(out, 'is_highest_put_oi') == [100.0]
    assert flagged(out, 'is_second_highest_put_oi') == [105.0]


def test_the_incumbent_keeps_rank_ONE_on_a_tie():
    """
    110 held the call wall last snapshot. Now 100, 110 and 115 tie at the top:
    110 keeps rank 1 although 100 is lower. Rank 2 goes to the lowest of what
    remains tied (100), because its own incumbent, 105, is not among them.
    """
    df = chain([100, 105, 110, 115], spot=107.0,
               ce_oi=[500, 10, 500, 500], pe_oi=[1, 1, 1, 1])
    out = M.mark_oi_leaders_on_filtered_data(
        df.copy(deep=True), prior(call_1st=110.0, call_2nd=105.0))
    assert flagged(out, 'is_highest_call_oi') == [110.0]
    assert flagged(out, 'is_second_highest_call_oi') == [100.0]


def test_the_incumbent_keeps_rank_TWO_on_a_tie():
    """
    Rank 1 is settled outright by a strictly larger OI (115). The runner-up is
    a tie between 100 and 110; 110 held rank 2 last snapshot and keeps it,
    although 100 is lower.
    """
    df = chain([100, 105, 110, 115], spot=107.0,
               ce_oi=[500, 10, 500, 900], pe_oi=[1, 1, 1, 1])
    out = M.mark_oi_leaders_on_filtered_data(
        df.copy(deep=True), prior(call_1st=115.0, call_2nd=110.0))
    assert flagged(out, 'is_highest_call_oi') == [115.0]
    assert flagged(out, 'is_second_highest_call_oi') == [110.0]


def test_incumbency_never_overrides_a_strictly_larger_oi():
    """A TIE rule only. 100 held rank 1; 110 now carries more OI; 110 is the wall."""
    df = chain([100, 105, 110], spot=104.0, ce_oi=[500, 10, 600])
    out = M.mark_oi_leaders_on_filtered_data(
        df.copy(deep=True), prior(call_1st=100.0, call_2nd=105.0))
    assert flagged(out, 'is_highest_call_oi') == [110.0]
    assert flagged(out, 'is_second_highest_call_oi') == [100.0]


def test_the_hint_is_keyed_per_symbol_and_expiry():
    """A hint for one group never reaches another: the other group falls to the
    lowest strike, and a hint naming a strike absent from the ladder is inert."""
    a = chain([100, 105], spot=104.0, ce_oi=[500, 500], sym='asset_1_NSE_EQ', exp='2026-07-28')
    b = chain([200, 205], spot=204.0, ce_oi=[500, 500], sym='asset_2_IDX_I', exp='2026-08-25')
    out = M.mark_oi_leaders_on_filtered_data(
        pd.concat([a, b], ignore_index=True),
        {('asset_1_NSE_EQ', '2026-07-28'): {'call_1st': 105.0},
         ('asset_2_IDX_I', '2026-08-25'): {'call_1st': 999.0}})
    assert flagged(out, 'is_highest_call_oi') == [105.0, 200.0]


def test_the_engine_reads_each_expirys_MOST_RECENT_walls_as_the_hint(tmp_path):
    """
    The hint's producer: one GROUP BY expiry query under MAX(timestamp), keyed
    exactly as the marker consumes it. The older row of each expiry must lose.
    """
    import sqlite3
    from services.engine import PersonalDhanClient

    conn = sqlite3.connect(str(tmp_path / "options.db"))
    try:
        conn.execute("""
            CREATE TABLE oi_ratios (
                timestamp TEXT, underlying_symbol TEXT, expiry TEXT,
                call_highest_strike REAL, call_second_highest_strike REAL,
                put_highest_strike REAL, put_second_highest_strike REAL)
        """)
        conn.executemany("INSERT INTO oi_ratios VALUES (?,?,?,?,?,?,?)", [
            ('2026-07-01T10:00:00', 'asset_1_NSE_EQ', '2026-07-28', 100., 105., 95., 90.),
            ('2026-07-01T10:05:00', 'asset_1_NSE_EQ', '2026-07-28', 110., 100., 95., 85.),
            ('2026-07-01T10:05:00', 'asset_1_NSE_EQ', '2026-08-25', 120., 115., 0.0, 0.0),
            ('2026-07-01T10:05:00', 'asset_2_IDX_I',  '2026-07-28', 300., 305., 295., 290.),
        ])
        hint = PersonalDhanClient._fetch_prior_leaders('asset_1_NSE_EQ', conn)
        assert PersonalDhanClient._fetch_prior_leaders('asset_9_NSE_EQ', conn) == {}
    finally:
        conn.close()

    assert hint == {
        ('asset_1_NSE_EQ', '2026-07-28'): {'call_1st': 110., 'call_2nd': 100.,
                                           'put_1st': 95., 'put_2nd': 85.},
        ('asset_1_NSE_EQ', '2026-08-25'): {'call_1st': 120., 'call_2nd': 115.,
                                           'put_1st': 0.0, 'put_2nd': 0.0},
    }


def test_groups_are_marked_independently():
    """Each (underlying_symbol, expiry) gets its own walls."""
    a = chain([100, 105], spot=104.0, ce_oi=[10, 900], sym='asset_1_NSE_EQ', exp='2026-07-28')
    b = chain([200, 205], spot=204.0, ce_oi=[900, 10], sym='asset_2_IDX_I', exp='2026-08-25')
    out = marked(pd.concat([a, b], ignore_index=True))
    assert flagged(out, 'is_highest_call_oi') == [105.0, 200.0]


# --------------------------------------------------------------- ratios
def test_ratio_is_second_over_first():
    df = chain([100, 105], spot=104.0, ce_oi=[1000, 250], pe_oi=[400, 100])
    rows = M.compute_oi_ratios(marked(df))
    assert len(rows) == 1
    r = rows[0]
    assert r['call_highest_oi'] == 1000
    assert r['call_second_highest_oi'] == 250
    assert r['call_ratio'] == pytest.approx(0.25)
    assert r['put_ratio'] == pytest.approx(0.25)


def test_ratio_is_zero_when_the_first_wall_has_no_oi():
    """Guards the division. Zero OI everywhere must not raise."""
    df = chain([100, 105], spot=104.0, ce_oi=[0, 0], pe_oi=[0, 0])
    r = M.compute_oi_ratios(marked(df))[0]
    assert r['call_ratio'] == 0.0
    assert r['put_ratio'] == 0.0


def test_a_missing_wall_reports_zero_oi_and_zero_strike():
    """
    The convention the scorer and hit_trigger_daemon read: an absent second wall
    is OI 0 and strike 0.0, NOT null. A single-strike side has no second wall.
    """
    r = M.compute_oi_ratios(marked(chain([100], spot=100.0)))[0]
    assert r['call_second_highest_oi'] == 0
    assert r['call_second_highest_strike'] == 0.0
    assert r['put_second_highest_oi'] == 0
    assert r['put_second_highest_strike'] == 0.0


def test_an_exact_tie_at_the_wall_sets_the_flag():
    """Two CE strikes share the leader's OI: the call wall was decided by the
    incumbency rule, and the row says so. The put wall stands alone."""
    df = chain([100, 105, 110], spot=104.0, ce_oi=[500, 500, 10], pe_oi=[900, 10, 20])
    r = M.compute_oi_ratios(marked(df))[0]
    assert r['call_wall_tied'] == 1
    assert r['put_wall_tied'] == 0


def test_a_tie_at_rank_two_only_is_NOT_a_wall_tie():
    """Only a tie at the LEADER's OI is flagged — the runner-up tying with the
    third strike leaves the wall's identity unambiguous."""
    df = chain([100, 105, 110], spot=104.0, ce_oi=[900, 500, 500])
    assert M.compute_oi_ratios(marked(df))[0]['call_wall_tied'] == 0


def test_a_missing_wall_is_not_tied():
    r = M.compute_oi_ratios(marked(chain([100, 105], spot=104.0, sides=('CE',))))[0]
    assert r['put_wall_tied'] == 0


def test_one_row_per_symbol_expiry_group():
    a = chain([100, 105], spot=104.0, sym='asset_1_NSE_EQ', exp='2026-07-28')
    b = chain([200, 205], spot=204.0, sym='asset_2_IDX_I', exp='2026-08-25')
    rows = M.compute_oi_ratios(marked(pd.concat([a, b], ignore_index=True)))
    assert len(rows) == 2
    assert {r['underlying_symbol'] for r in rows} == {'asset_1_NSE_EQ', 'asset_2_IDX_I'}


def test_empty_frame_yields_no_rows():
    """Empty maps to the caller's False, which records `success_no_ratios`."""
    assert M.compute_oi_ratios(chain([100], 100.0).iloc[0:0]) == []


def test_compute_oi_ratios_writes_nothing():
    """It is pure — the caller owns the transaction. No connection is taken."""
    import inspect
    assert 'conn' not in inspect.signature(M.compute_oi_ratios).parameters


# ---------------------------------------------------------------- merge
def test_strikes_outside_the_window_come_back_False():
    full = chain([100 + 5 * i for i in range(10)], spot=122.0)
    window = marked(M.filter_strikes_for_oi_processing(full.copy(deep=True), strike_range=2))
    out = M.merge_oi_results_back_to_full_dataset(full.copy(deep=True), window)

    assert len(out) == len(full)                      # nothing dropped
    for col in M.OI_MARKING_COLUMNS:
        assert col in out.columns
        # every flagged strike is one the window actually contained
        assert set(out[out[col]]['strike']) <= set(window['strike'])


def test_an_empty_window_sets_every_flag_False():
    full = chain([100, 105, 110], spot=104.0)
    out = M.merge_oi_results_back_to_full_dataset(full.copy(deep=True), full.iloc[0:0])
    for col in M.OI_MARKING_COLUMNS:
        assert not out[col].any()


def test_merge_preserves_row_count_and_marks_survive():
    full = chain([100, 105], spot=104.0, ce_oi=[10, 900])
    window = marked(full)
    out = M.merge_oi_results_back_to_full_dataset(full.copy(deep=True), window)
    assert len(out) == len(full)
    assert flagged(out, 'is_highest_call_oi') == [105.0]
