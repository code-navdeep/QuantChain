"""
PCR DIRECTION — the detail panel's Total OI card tint, `get_card_style(row_data)`.

HIGH PCR IS BULLISH. It was inverted until 2026-08-07, and the card was the
only surface in the app that disagreed with everything else:

    the GEX reading        PCR > 1 is the traditional bullish/stable signal for India
    the market fact        Indian retail SELLS puts, so heavy put OI is written
                           by people betting the price holds up
    wall semantics         put_wall answers "where will drops stop?" — support
    the palette itself     PE badges are bull green, CE badges are bear red

A put-heavy chain — a thick floor beneath the price — rendered RED on the card
while the rest of the app showed that same asset's put walls GREEN.

Bands, per the user 2026-08-07:

        pcr > 1.2     strong bullish
    1.0 < pcr <= 1.2  bullish
        pcr == 1.0    NEUTRAL — balanced, and the no-data destination
    0.8 <= pcr < 1.0  bearish
        pcr < 0.8     strong bearish

Pure functions: dicts and floats in, style dicts out. No app, no database.
"""
import inspect
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# theme.py OWNS both of these — LEDGER and get_card_style. They were reached
# through dashboard.app until 2026-08-29 only because app re-bound every name it
# moved; those re-binds are gone.
from dashboard import theme as D

LEDGER = D.LEDGER
NAN = float('nan')


def tint(pcr):
    """The card style for a given pcr. Pass ... to omit the key entirely."""
    return D.get_card_style({} if pcr is ... else {'pcr': pcr})


# ============================================================================
# get_card_style — the Total OI card
# ============================================================================
def test_card_type_parameter_is_gone():
    """
    One caller ever passed it, always the literal 'total_oi'. Dead generality:
    the body was a single `if card_type == 'total_oi':` wrapping everything.
    """
    assert list(inspect.signature(D.get_card_style).parameters) == ['row_data']


# ------------------------------------------------------------- direction
def test_high_pcr_is_strongly_BULLISH():
    """⚠ Was bearish until 2026-08-07. Put-dominated = supported = bullish."""
    style = tint(1.5)
    assert style['backgroundColor'] == LEDGER['bull_bg']
    assert style['color'] == LEDGER['bull']


def test_mildly_high_pcr_is_mildly_bullish():
    style = tint(1.1)
    assert style['backgroundColor'] == LEDGER['ink_050']   # border only, no fill
    assert style['color'] == LEDGER['bull']


def test_mildly_low_pcr_is_mildly_bearish():
    style = tint(0.9)
    assert style['backgroundColor'] == LEDGER['ink_050']
    assert style['color'] == LEDGER['bear']


def test_low_pcr_is_strongly_BEARISH():
    """⚠ Was bullish until 2026-08-07. Call-dominated = overhead supply."""
    style = tint(0.5)
    assert style['backgroundColor'] == LEDGER['bear_bg']
    assert style['color'] == LEDGER['bear']


@pytest.mark.parametrize("pcr,expected", [
    (1.21, 'bull_strong'), (1.2, 'bull_mild'), (1.01, 'bull_mild'),
    (1.0, 'neutral'), (0.99, 'bear_mild'), (0.8, 'bear_mild'),
    (0.79, 'bear_strong'),
])
def test_threshold_boundaries(pcr, expected):
    """
    The exact edges: > 1.2 strong bull, > 1.0 mild bull, == 1.0 neutral,
    >= 0.8 mild bear, else strong bear. Pinned because they are bare literals
    with no name, and an accidental >= for > would move a whole band.
    """
    style = tint(pcr)
    actual = {
        (LEDGER['bull_bg'], LEDGER['bull']): 'bull_strong',
        (LEDGER['ink_050'], LEDGER['bull']): 'bull_mild',
        (LEDGER['ink_050'], LEDGER['ink_800']): 'neutral',
        (LEDGER['ink_050'], LEDGER['bear']): 'bear_mild',
        (LEDGER['bear_bg'], LEDGER['bear']): 'bear_strong',
    }[(style['backgroundColor'], style['color'])]
    assert actual == expected


# ------------------------------------------------------------ missing data
@pytest.mark.parametrize("pcr", [None, 0, 0.0, ...],
                         ids=['none', 'zero_int', 'zero_float', 'missing'])
def test_absent_pcr_is_neutral(pcr):
    style = tint(pcr)
    assert style['border'] == f"1px solid {LEDGER['amber_bg']}"
    assert style['color'] == LEDGER['ink_800']


def test_nan_pcr_is_neutral_not_bearish():
    """
    ⚠ THE REGRESSION GUARD. NaN is TRUTHY, so `or 1.0` never caught it, and NaN
    compares False against every threshold — so without the explicit
    `pcr != pcr` test it falls through to the final else.

    That else USED to be _bull_strong(); since the direction was corrected it is
    _bear_strong(). So this test flipped with the bands: it now asserts the
    absence of a BEARISH tint. Checking against bull here would pass forever
    while testing nothing.

    Asserted against the specific wrong styles, not just "equals neutral", so a
    failure says which wrong thing it produced.
    """
    style = tint(NAN)
    assert style['border'] == f"1px solid {LEDGER['amber_bg']}", "NaN is not neutral"
    assert style['backgroundColor'] != LEDGER['bear_bg'], "NaN rendered as strong bear"
    assert style['color'] != LEDGER['bear'], "NaN rendered with bear text"


def test_neutral_branch_survives():
    """
    ⚠ The bands the user specified name no neutral, and 1.0 sits on the boundary
    between bearish and bullish. It must NOT be folded into either: it is where
    the missing-data fallback lands. Merge it and absent data reads as a
    direction again — the exact bug fixed the same day.
    """
    assert tint(1.0)['border'] == f"1px solid {LEDGER['amber_bg']}"
    assert tint(None)['border'] == tint(1.0)['border']


# ----------------------------------------------------------- invariants
def test_every_result_carries_the_full_card_chrome():
    """
    The five branches MUTATE a shared base_style by closure rather than returning
    their own. If one ever drops a key the card loses its padding or radius, and
    only that branch is affected — easy to miss in a rare tint.
    """
    for pcr in (1.5, 1.1, 1.0, 0.9, 0.5, NAN, None):
        style = tint(pcr)
        for key in ('backgroundColor', 'padding', 'borderRadius',
                    'marginBottom', 'border', 'color'):
            assert key in style, f"pcr={pcr!r} lost {key}"


def test_calls_do_not_leak_into_each_other():
    """base_style is rebuilt per call; a hoisted dict would bleed between assets."""
    assert tint(1.5)['color'] == LEDGER['bull']
    assert tint(0.5)['color'] == LEDGER['bear']
    assert tint(1.5)['color'] == LEDGER['bull']
