"""
Bias categorisation — the single rule for turning a conviction number into a
direction.

WHY SIGN ONLY. This previously existed as five separate implementations running
three different threshold schemes: seven bands at +-7/+-3 (pies, Telegram, table
row tints), five bands at +-3 (detail panel card), and sign only (the table's
Conviction column). On one table row the Conviction column said BULL for +0.1 and
+9.9 alike, the row tint distinguished three bull levels, and the detail card used
a fourth grouping.

The +-7 / +-3 edges were arbitrary constants sitting on top of a scale that was
never calibrated. Strength bands over an uncalibrated scale are false precision.
Sign is the part that is unambiguously correct today -- and since 2026-11-14 the
number is the net streak, a count, so a band would have to be a count too.

When strength bands come back, they should be derived from the observed
distribution of the net streak (quantiles over live data), not hardcoded.

NEUTRAL IS NOT SPLIT HERE. A conviction of 0 can mean two different things: no
live thesis on either side, or two live theses that cancel. That distinction is
not derivable from the number, so it is not this module's job. The pie charts
split it using a live-thesis flag (see PIE_* below); Telegram and the table
neither know nor need it.
"""

# ---------------------------------------------------------------- direction

BULLISH = 'bullish'
BEARISH = 'bearish'
NEUTRAL = 'neutral'


def categorize_conviction(conviction) -> str:
    """
    Direction for a conviction value. Sign only.

    None and NaN both read NEUTRAL — a missing conviction is not a direction.
    Exactly 0 is NEUTRAL too (either no thesis, or two that cancel; this function
    cannot tell, and does not try).
    """
    if conviction is None or conviction != conviction:   # NaN != NaN
        return NEUTRAL
    if conviction > 0:
        return BULLISH
    if conviction < 0:
        return BEARISH
    return NEUTRAL


def bias_label(direction: str) -> str:
    """Display word for a direction — used by the Telegram alert body."""
    return {BULLISH: 'Bullish', BEARISH: 'Bearish'}.get(direction, 'Neutral')


# ------------------------------------------------------------- pie charts

# The pies split NEUTRAL in two, using a live-thesis flag the caller supplies.
# Keys are opaque: never parse them (the previous pie split the key on '_' to
# recover the label, which constrained every key to exactly one underscore).
PIE_BULLISH = BULLISH
PIE_BEARISH = BEARISH
PIE_NEUTRAL_BALANCED = 'neutral_balanced'   # live theses that cancel
PIE_NEUTRAL_NONE = 'neutral_none'           # no live thesis on either side

PIE_LABELS = {
    PIE_BULLISH:          'Bullish',
    PIE_BEARISH:          'Bearish',
    PIE_NEUTRAL_BALANCED: 'Neutral — Balanced',
    PIE_NEUTRAL_NONE:     'Neutral — No Thesis',
}

# Palette keys resolved by the caller against LEDGER, so this module stays free
# of dashboard imports.
PIE_COLOR_ROLES = {
    PIE_BULLISH:          'bull',
    PIE_BEARISH:          'bear',
    PIE_NEUTRAL_BALANCED: 'ink_900',   # lightest — a live but cancelled view
    PIE_NEUTRAL_NONE:     'ink_500',   # muted grey — nothing live at all
}

# Fixed slice order so the pies do not reshuffle between refreshes.
PIE_ORDER = [PIE_BULLISH, PIE_BEARISH, PIE_NEUTRAL_BALANCED, PIE_NEUTRAL_NONE]


def pie_category(conviction, has_live_thesis: bool) -> str:
    """
    Pie slice for one asset. Only NEUTRAL consults has_live_thesis:
    a live thesis with net-zero conviction is two stories cancelling, which is
    the opposite of "no view" and should not share a slice with it.
    """
    direction = categorize_conviction(conviction)
    if direction != NEUTRAL:
        return direction
    return PIE_NEUTRAL_BALANCED if has_live_thesis else PIE_NEUTRAL_NONE


# -------------------------------------------------------- table row tints

# Dash filter_query strings are evaluated in the browser, so they cannot call
# this module at runtime — they are built from it when the layout is constructed.
# `{{...}}` survives the f-string as the single braces Dash expects.
def table_filter_queries(column: str = 'combined_conviction'):
    """[(direction, filter_query)] for style_data_conditional, in tint order."""
    return [
        (BULLISH, f'{{{column}}} > 0'),
        (BEARISH, f'{{{column}}} < 0'),
        (NEUTRAL, f'{{{column}}} = 0 || {{{column}}} is nil'),
    ]
