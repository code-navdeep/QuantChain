"""
selectors — which column am I reading, and which pill is lit.

Two jobs that belong together because they fail the same way: **silently**.

  * A mistyped tier suffix is a `.get()` that returns None for ever. It renders
    as an empty cell, which is indistinguishable from "no history yet".
  * A hand-written pill id is a button that renders, is clickable, and selects
    nothing — the callbacks map an id back to a number, so `charts-rv-22-btn`
    written by hand after the tenor moved is a live control wired to nothing.

So every column name and every element id here is GENERATED from the one list
that defines it, never f-strung at a call site.

⚠ A REBUILT PILL LOOKS LIKE A CLICK.

`n_clicks` buttons inside a container that gets re-rendered — the Overlay's RV
and Lookback pills — come back with n_clicks reset to 0, Dash reads that as a
prop change, and the callback fires from a click nobody made. Their callbacks
therefore carry the triggered-value guard: a real click reports 1 or more, a
rebuild exactly 0. See `_pill` below.
"""

from dash import html

from analytics import zscore as analytics_zscore
from market import iv_rules
from dashboard.theme import LEDGER


def _tiered(base, tier):
    """
    The column holding `base` at one lookback tier — `('call_z', 90)` -> `call_z_90`.

    Generated from `analytics.zscore`, never f-strung here. A mistyped suffix is
    a `.get()` that returns None for ever, which renders as an empty cell and
    reads exactly like "no data yet".
    """
    return analytics_zscore.tier_suffixed(base)[tier]


def rv_pill_id(prefix, window):
    """
    The id of one RV-window pill — `('charts', 90)` -> `charts-rv-90-btn`.

    ⚠ THE IDS MATTER AS MUCH AS THE LABELS. The toggle callbacks map an id back
    to a window number, so a hand-written `charts-rv-22-btn` after the tenor
    moved is a button that renders, is clickable, and silently selects nothing.
    """
    return f'{prefix}-rv-{window}-btn'


# Ascending, so both RV bars and the Overlay's Lookback bar read the same way.
# The Lookback pills already reverse LOOKBACK_TIERS for the same reason.
RV_PILLS = tuple(sorted(iv_rules.RV_WINDOWS))


def _iv_z_columns():
    """
    The per-tier IV spread-z columns — `call_z_252` … `put_z_22`.

    Generated from the same tier list the calculator writes from, so the read
    and the write cannot name different columns. A hand-written name here is a
    `.get()` returning None for ever, which renders as an empty badge and is
    indistinguishable from "no history yet".
    """
    return tuple(_tiered(f'{side}_z', tier)
                 for side in ('call', 'put')
                 for tier in analytics_zscore.LOOKBACK_TIERS)


def _iv_alert(row, side, tier):
    """
    OVERPRICED / UNDERPRICED for one side at one tier, or (None, None).

    ⚠ DERIVED HERE, NOT STORED. iv_signals holds only the z. The category is a
    RENDERING of it against thresholds, and it comes from iv_rules — the one
    rule, so a badge, a chart marker and a log line cannot disagree.
    """
    if not row:
        return None, None
    return iv_rules.classify(row.get(_tiered(f'{side}_z', tier)))


# The lookback selector. Every IV z-score is stored at all four tiers, so the
# Overlay's markers have to be told which one they are judged at.
#
# ⚠ REVERSED FOR DISPLAY — ascending, to match the RV-window bars.
#
# `analytics.zscore.LOOKBACK_TIERS` is deliberately longest-first, which is right
# for the cascade and wrong on screen: it would render `252d 180d 90d 22d` beside
# RV bars rendering `25d 90d 180d 252d`, two selectors running in opposite
# directions.
#
# **Do not "fix" this by reversing LOOKBACK_TIERS itself.** That tuple sets the
# order the per-tier IV columns are generated in, which is the physical column
# order of iv_signals — so reversing it would reshuffle the schema, and require
# recreating the database, for a cosmetic change.
#
# Still derived from the one source rather than hand-written, so a tier added
# there appears here automatically.
TIER_PILLS = tuple(reversed(analytics_zscore.LOOKBACK_TIERS))

# The tier shown until someone picks another. The SHORTEST, because a tier needs
# that many daily readings before it can produce any reading at all — so for the
# first several months it is the only one with data. Derived rather than
# written as 22, which would be a third place that literal appears and would
# quietly stop meaning "the shortest" if the tier set ever moved.
DEFAULT_TIER = min(analytics_zscore.LOOKBACK_TIERS)


def _tier_pill_style(active):
    """
    The ONE pill treatment — the Overlay's Lookback bar and both RV-window bars.

    ⚠ IT USED TO BE THREE COPIES, and this docstring used to claim they were
    "identical treatment", which was false for both of the others. They agreed on
    every property except the two that show:

        _tier_pill_style   3px 9px   10px
        _win_btn           4px 12px  11px   <- Charts IV/RV, visibly larger
        _rv_win_btn        4px 10px  10px

    Two selectors sitting on one tab, rendering at different sizes, because the
    tier bars were generated while the RV bars were typed out by hand. Generating
    the RV bars removed the asymmetry that let them drift; this removes the drift.
    """
    return {
        'padding': '3px 9px',
        'fontFamily': LEDGER['ff_mono'],
        'fontSize': '10px',
        'letterSpacing': '0.08em',
        'cursor': 'pointer',
        'fontWeight': 700 if active else 400,
        'color': LEDGER['ink_900'] if active else LEDGER['ink_500'],
        'backgroundColor': LEDGER['ink_200'] if active else 'transparent',
        'border': f"1px solid {LEDGER['ink_300']}",
        'borderRadius': '3px',
        'textAlign': 'center',
        'userSelect': 'none',
    }


def _pill(label, btn_id, active):
    """
    One toggle pill. Every selector bar in the app builds its buttons here.

    `n_clicks=0` is deliberate and load-bearing — see the phantom-click note at
    the top of this module. `html.Div` defaults it to 0 anyway, so the
    explicit reset changes no value; it makes a REBUILD distinguishable from a
    real click, because a rebuild reports exactly 0 and a click always >= 1.
    Remove it and the callbacks' triggered-value guards have nothing to test.
    """
    return html.Div(label, id=btn_id, n_clicks=0, style=_tier_pill_style(active))


def tier_pill_id(prefix, tier):
    """`('overlay', 90)` -> `overlay-tier-90-btn`. The Lookback pills' ids."""
    return f'{prefix}-tier-{tier}-btn'
