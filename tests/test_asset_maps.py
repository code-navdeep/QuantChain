"""
asset_config's symbol-keyed lookup maps — the four dictionaries the dashboard's
pies, marquee and tables are built from, plus the index name vocabulary.

Pins behaviour directly. It CANNOT be a differential: the four dashboard loaders
these replaced (`load_asset_mapping`, `load_asset_index_data`,
`load_asset_heavy_data`, `load_asset_weight_data`) were deleted at extraction,
verified first — 695 assertions, 0 deviations — but that script can no longer run.

Census figures are asserted as RELATIONSHIPS against the CSV frame, never as
hardcoded counts. A test that hardcodes "21 heavy assets" fails the next time the
CSV legitimately changes, which teaches people to ignore it. The rules below hold
for any CSV.
"""
import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import asset_config as AC


@pytest.fixture(scope='module')
def frame():
    return AC.get_assets_df()


# ------------------------------------------------------- coverage
def test_every_asset_appears_in_every_scalar_map():
    """name/index/heavy describe EVERY asset — absence would be a silent dropout."""
    n = len(AC.get_all_assets())
    assert len(AC.get_name_map()) == n
    assert len(AC.get_index_map()) == n
    assert len(AC.get_heavy_map()) == n


def test_keys_are_real_composite_symbols():
    """
    Keys must be the `asset_{id}_{segment}` identity, not a bare asset_id.

    asset_id alone is NOT unique — 25 is BankNifty on IDX_I and ADANIENT on
    NSE_EQ in the current CSV — so a map keyed on it would merge two unrelated
    instruments into one entry.
    """
    for m in (AC.get_name_map(), AC.get_index_map(),
              AC.get_heavy_map(), AC.get_weight_map()):
        for sym in m:
            asset_id, segment = AC.parse_underlying_symbol(sym)   # raises if malformed
            assert AC.get_asset(asset_id, segment) is not None


def test_name_map_matches_assetinfo():
    for a in AC.get_all_assets():
        sym = AC.underlying_symbol(a.asset_id, a.segment_code)
        assert AC.get_name_map()[sym] == a.asset_name


# ------------------------------------------------------- the 'nan' guard
def test_no_map_value_is_the_literal_string_nan():
    """
    THE GUARD. pandas hands a blank cell back as NaN and str(NaN) is 'nan' — a
    fabricated three-character value no CSV cell contains. `index` produced it
    until 2026-08-06.

    On the current CSV the only blank `index` cells belong to the four INDEX
    instruments, and asset_belongs_to_index answers False for both '' and 'nan',
    so nothing visible moved. It becomes a real defect the moment a STOCK has a
    blank cell — that stock then silently leaves its pie.
    """
    assert 'nan' not in AC.get_index_map().values()
    assert 'nan' not in AC.get_heavy_map().values()


def test_blank_cells_become_empty_string(frame):
    """A blank cell is '', which every consumer's `if not value` guard reads as absent."""
    blank_index = {AC.underlying_symbol(r['asset_id'], r['segment_code'])
                   for _, r in frame.iterrows() if pd.isna(r.get('index'))}
    for sym in blank_index:
        assert AC.get_index_map()[sym] == ''


def test_membership_counts_track_the_csv(frame):
    """
    Census as a RELATIONSHIP, not a recorded number: the map must carry exactly as
    many non-blank entries as the CSV has non-blank cells. Catches a consolidation
    that drops assets, without breaking when the CSV is edited.
    """
    for column, getter in (('index', AC.get_index_map), ('heavy', AC.get_heavy_map)):
        csv_nonblank = sum(1 for _, r in frame.iterrows() if not pd.isna(r.get(column))
                           and str(r[column]).strip())
        map_nonblank = sum(1 for v in getter().values() if v)
        assert map_nonblank == csv_nonblank, column


# ------------------------------------------------------- multi-value cells
def test_comma_separated_categories_survive_intact():
    """
    `heavy` and `index` hold comma-separated categories — 'Bank_heavy,Nifty_heavy'.
    They are stored RAW and split by the consumer. `heavy` was declared `bool` until
    2026-08-05 and coerced by a membership test, which made EVERY asset's value
    False; nothing about that was visible until someone counted.
    """
    multi = [v for v in AC.get_heavy_map().values() if ',' in v]
    assert multi, "expected at least one multi-category heavy asset"
    for v in multi:
        parts = [p.strip() for p in v.split(',')]
        assert len(parts) > 1
        assert all(parts), f"empty category in {v!r}"


# ------------------------------------------------------- index vocabulary
def test_index_names_is_the_shared_vocabulary():
    assert AC.INDEX_NAMES == ("NIFTY", "BankNifty", "Midcap", "Sensex")


def test_weight_map_inner_keys_are_index_names():
    """
    The weighted pies look a name up as a key INSIDE this map. If the two
    vocabularies could drift, a mismatch would produce a permanently empty
    weighted pie with no error anywhere.
    """
    inner = {name for v in AC.get_weight_map().values() for name in v}
    assert inner <= set(AC.INDEX_NAMES)


def test_index_cells_reference_known_index_names(frame):
    """Every membership token in the CSV must be a name the pies actually build."""
    for value in AC.get_index_map().values():
        if not value:
            continue
        for token in (t.strip() for t in value.split(',')):
            assert token in AC.INDEX_NAMES, token


# ------------------------------------------------------- heavy vocabulary
def test_heavy_categories_are_the_four_the_csv_uses():
    assert AC.HEAVY_CATEGORIES == (
        "Nifty_heavy", "Bank_heavy", "Midcap_heavy", "Sensex_heavy")


def test_every_heavy_category_is_carried_by_at_least_one_asset():
    """
    A category no asset carries renders a pie IDENTICAL to a legitimately empty
    one — no error, no log line. So a typo or a CSV rename would never surface on
    screen. This is the only place it can be caught.
    """
    tagged = {t.strip() for v in AC.get_heavy_map().values() if v
              for t in v.split(',')}
    for category in AC.HEAVY_CATEGORIES:
        assert category in tagged, category


def test_heavy_cells_reference_known_categories():
    """The converse: no CSV tag may be outside the vocabulary the pies build."""
    tagged = {t.strip() for v in AC.get_heavy_map().values() if v
              for t in v.split(',')}
    assert tagged <= set(AC.HEAVY_CATEGORIES), tagged - set(AC.HEAVY_CATEGORIES)


def test_heavy_names_are_NOT_derivable_from_index_names():
    """
    ⚠ THE ONE THAT MATTERS. The two vocabularies disagree in two of four cases:

        NIFTY     -> Nifty_heavy    case differs
        BankNifty -> Bank_heavy     truncated

    so the obvious f"{name}_heavy" yields NIFTY_heavy and BankNifty_heavy, which
    match nothing in the CSV — two permanently empty pies, silently.

    This test exists so that "simplification" fails HERE rather than on screen.
    If it ever fails because the CSV was renamed to make derivation valid, delete
    the test deliberately — do not adjust it to keep passing.
    """
    derived = [f"{name}_heavy" for name in AC.INDEX_NAMES]
    not_matching = [d for d in derived if d not in AC.HEAVY_CATEGORIES]
    assert not_matching == ["NIFTY_heavy", "BankNifty_heavy"]


# ------------------------------------------------------- only real weights
def test_no_nan_ever_enters_the_weight_map():
    """
    ⚠ THIS TEST WAS THE OPPOSITE UNTIL 2026-08-28.

    It asserted a nan WAS present, because the gate was truthiness and bool(nan)
    is True — a blank CSV cell was stored as if it were a weight. The weighted
    pies then summed it, and anything + nan is nan, so ONE blank cell wiped out an
    entire pie slice. The sentiment chart gated `w > 0` and dropped the same
    asset instead, so the two charts disagreed about the same row.

    The gate is now `> 0`, which rejects nan, blank and zero in one comparison.
    A nan reaching this map again means the gate was reverted.
    """
    values = [w for v in AC.get_weight_map().values() for w in v.values()]
    assert values
    assert not any(w != w for w in values), (
        "a nan weight is in the map — the `> 0` gate in _build_weight_map was "
        "reverted to truthiness, and one blank cell can now nan out a pie slice")


def test_real_weights_are_positive_floats():
    for v in AC.get_weight_map().values():
        for w in v.values():
            assert isinstance(w, float)
            assert w > 0, w                # nothing else is a weight


# ------------------------------------------------------- contract
def test_accessors_return_the_live_map_not_a_copy():
    """
    Same contract get_asset() already has for AssetInfo: these are read-only
    lookup tables and are handed out directly. A copy would be false comfort on
    get_weight_map(), whose values are dicts a shallow copy still shares.
    """
    assert AC.get_name_map() is AC.get_name_map()
    assert AC.get_index_map() is AC.get_index_map()
    assert AC.get_heavy_map() is AC.get_heavy_map()
    assert AC.get_weight_map() is AC.get_weight_map()
