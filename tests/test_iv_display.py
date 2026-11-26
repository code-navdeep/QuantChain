"""
The IV display after the alert columns were dropped.

`iv_signals` stores a z at every lookback tier and no category at all. So
OVERPRICED / UNDERPRICED is DERIVED here, at render time, through
`iv_rules.classify` — the same rule the calculator's log line uses, so a badge, a
chart marker and a log line cannot disagree about one row.

`test_the_alert_is_derived_from_the_z_not_read_from_a_column` is the one to keep:
a row carrying only z values must still produce a badge. If anyone reintroduces a
stored category, that is where it will show.

Pure functions and layout inspection. No app is served and no database is read.

Run:  venv/bin/python -m pytest tests/test_iv_display.py -q
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# selectors.py OWNS all six names this file reaches — DEFAULT_TIER, RV_PILLS,
# TIER_PILLS, _iv_alert, _iv_z_columns and rv_pill_id. The panel builders it
# drives are imported locally as PN, below.
from dashboard import selectors as D  # noqa: E402
from market import iv_rules  # noqa: E402
from analytics.zscore import LOOKBACK_TIERS  # noqa: E402


def _row(**z):
    """A signal row carrying only per-tier z values."""
    return {f'{side}_z_{tier}': z.get(f'{side}{tier}')
            for side in ('call', 'put') for tier in LOOKBACK_TIERS}


# ============================================================================
# ⚠ Derived, not stored
# ============================================================================
def test_the_alert_is_derived_from_the_z_not_read_from_a_column():
    """
    ⚠ THE ONE TO KEEP. The row has no alert column at all — only z values — and
    a badge must still come out.
    """
    row = _row(call22=2.5, put22=-3.5)

    assert D._iv_alert(row, 'call', 22) == (iv_rules.OVERPRICED, iv_rules.MODERATE)
    assert D._iv_alert(row, 'put', 22) == (iv_rules.UNDERPRICED, iv_rules.HIGH)


def test_the_selected_tier_decides_the_badge():
    """Same row, two tiers, two different answers — the point of storing four."""
    row = _row(call22=2.5, call90=0.1)

    assert D._iv_alert(row, 'call', 22)[0] == iv_rules.OVERPRICED
    assert D._iv_alert(row, 'call', 90)[0] is None


def test_a_tier_with_no_reading_shows_nothing():
    """The long tiers stay silent for months. That is an absence, not a NEUTRAL."""
    assert D._iv_alert(_row(call22=2.5), 'call', 252) == (None, None)


def test_a_missing_row_is_not_an_error():
    assert D._iv_alert(None, 'call', 22) == (None, None)


def test_it_uses_the_SHARED_rule():
    """
    Not a private copy of the thresholds. The calculator's log line and this
    badge must classify one z identically, which is only guaranteed if both call
    iv_rules.classify.
    """
    for z in (-3.5, -2.5, -2.0, 0.0, 2.0, 2.5, 3.5):
        assert D._iv_alert(_row(call22=z), 'call', 22) == iv_rules.classify(z)


# ============================================================================
# The generated column names
# ============================================================================
def test_the_read_names_match_what_the_scorer_writes():
    """
    The display and the writer generate from one tier list. A hand-written name
    here is a `.get()` returning None for ever, which renders as an empty badge
    and is indistinguishable from "no history yet".
    """
    from calc import iv_calculator

    assert set(D._iv_z_columns()) == set(iv_calculator.z_columns())


def test_the_rv_pills_carry_the_tenor():
    """
    ⚠ The shortest RV pill is the CM TENOR, so it moved 22 -> 25. The shortest
    tier pill is a DEPTH OF HISTORY and did not. They are unrelated numbers that
    used to be equal, and `rv_25` beside a `22d` tier is correct.
    """
    assert D.RV_PILLS == tuple(sorted(iv_rules.RV_WINDOWS))
    assert min(D.RV_PILLS) == 25
    assert min(D.TIER_PILLS) == 22


def test_the_display_order_does_not_disturb_the_cascade():
    """
    `LOOKBACK_TIERS` stays longest-first. It sets the order the per-tier IV
    columns are generated in, which is the physical column order of iv_signals —
    reversing it there would reshuffle the schema for a cosmetic change. The
    ascending order the Overlay's Lookback pills show belongs to the view alone.
    """
    assert LOOKBACK_TIERS == (252, 180, 90, 22)
    assert D.TIER_PILLS == (22, 90, 180, 252)


def test_the_pill_ids_come_from_one_place():
    """
    The toggle callbacks map an id back to a window number. A hand-written stale
    id is a button that renders, is clickable, and selects nothing.
    """
    for prefix in ('charts', 'overlay'):
        for w in D.RV_PILLS:
            assert D.rv_pill_id(prefix, w) == f'{prefix}-rv-{w}-btn'


def test_the_default_tier_is_the_shortest():
    """
    The only tier with data for the first several months. Derived rather than
    written as 22, which would quietly stop meaning "the shortest".
    """
    assert D.DEFAULT_TIER == min(LOOKBACK_TIERS)


# ============================================================================
# ⚠ The card tint is gone
# ============================================================================
def test_the_iv_card_has_no_tint_branch():
    """
    ⚠ Source-level, and deliberate. The tint read `call_alert_daily or
    put_alert_daily`, which assumed ONE alert per side. With a z at every tier
    and no winner picked, choosing a designated tier just for the tint would put
    the single-winner decision back in the one place nobody would look for it.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    text = open(os.path.join(root, 'dashboard', 'app.py')).read()

    assert 'any_alert' not in text, "the IV card tint has come back"
    assert "iv_signal.get('call_alert_daily')" not in text


# ============================================================================
# ⚠ Three quantities wear a `d` suffix — each axis must be named
# ============================================================================
def _all_text(node):
    """Every string in a Dash component tree, flattened."""
    if isinstance(node, str):
        return [node]
    if isinstance(node, (list, tuple)):
        return [s for n in node for s in _all_text(n)]
    children = getattr(node, 'children', None)
    return _all_text(children) if children is not None else []


def test_both_day_axes_on_the_card_are_named(monkeypatch):
    """
    ⚠ THE ONE TO KEEP.

    The card shows rows from TWO different day-axes, stacked with one between
    the other two:

        CE  ...  22d, 90d          <- lookback tier: depth of HISTORY
        REALIZED VOL  RV (25d)     <- RV window: length of the RETURN sample
        VOVOL         22d          <- lookback tier again

    A third, the CM tenor, is what `call_iv` MEANS and is never printed.

    The tenor moved 22 -> 25 and the tier set correctly did not, so those
    numbers now disagree on screen. They are not the same axis and never were —
    but nothing about a bare `22d` beside a bare `25d` says so, and the natural
    inference is that one of them is wrong.

    So each section names its axis. Dropping those qualifiers breaks NOTHING:
    the card renders, every number stays correct, and the only casualty is the
    reader's belief. That is precisely why it needs a test.

    The uppercase is CSS (`textTransform`), so the tree carries lowercase.
    """
    row = {
        'call_iv': 18.5, 'put_iv': 17.2,
        'call_option_count': 2, 'put_option_count': 2,
        f'rv_{iv_rules.SPREAD_RV_WINDOW}': 14.2,
        'call_z_22': 2.4, 'put_z_22': 1.1,
        'call_vvol_22': 0.041, 'put_vvol_22': 0.038,
    }
    # Patched on dashboard.panel — _create_iv_card resolves its reader in ITS OWN
    # module globals, so patching app's re-exported copy would not reach it.
    from dashboard import panel as PN
    monkeypatch.setattr(PN, 'get_latest_iv_signal', lambda *a, **k: row)

    card = PN._create_iv_card({'underlying_symbol_raw': 'asset_25_IDX_I',
                               'expiry_raw': '2026-08-25'})
    text = ' '.join(_all_text(card))

    # Vacuity guard FIRST. If the fixture stops producing rows the assertions
    # below would pass against an empty card and assert nothing at all.
    tier_label = f'{min(LOOKBACK_TIERS)}d'
    rv_label = f'RV ({iv_rules.SPREAD_RV_WINDOW}d)'
    assert tier_label in text, "no lookback-tiered row rendered — test is vacuous"
    assert rv_label in text, "no RV-window row rendered — test is vacuous"

    # ...and they really are two different numbers, which is the whole problem.
    assert min(LOOKBACK_TIERS) != iv_rules.SPREAD_RV_WINDOW

    assert 'by lookback' in text, (
        "the lookback-tiered sections no longer name their axis — a reader "
        f"sees {tier_label} beside {rv_label} with nothing distinguishing them")
    assert 'by RV window' in text, (
        "the Realized Vol section no longer names its axis")


def test_the_qualifier_sits_on_every_tiered_section_not_just_one(monkeypatch):
    """
    Two sides plus VoVol are all lookback-indexed, so `by lookback` must appear
    three times. Qualifying only one of them leaves the other two ambiguous
    while looking, from a single assertion, as though the job were done.

    Counted over the JOINED text, not element-wise: CE and PE each carry a
    standalone span, while VoVol's is a suffix of its section title. Both are
    correct renderings, so counting list elements would find 2 and blame the
    code for the test's own assumption.
    """
    row = {
        'call_iv': 18.5, 'put_iv': 17.2,
        f'rv_{iv_rules.SPREAD_RV_WINDOW}': 14.2,
        'call_z_22': 2.4, 'put_z_22': 1.1,
        'call_vvol_22': 0.041, 'put_vvol_22': 0.038,
    }
    # Patched on dashboard.panel — _create_iv_card resolves its reader in ITS OWN
    # module globals, so patching app's re-exported copy would not reach it.
    from dashboard import panel as PN
    monkeypatch.setattr(PN, 'get_latest_iv_signal', lambda *a, **k: row)

    card = PN._create_iv_card({'underlying_symbol_raw': 'asset_25_IDX_I',
                               'expiry_raw': '2026-08-25'})
    text = ' '.join(_all_text(card))

    assert text.count('by lookback') == 3, (
        "expected CE, PE and VoVol each to name the lookback axis; "
        f"found {text.count('by lookback')}")
