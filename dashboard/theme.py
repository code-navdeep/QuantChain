"""
theme — the LEDGER design system: palette, plotly template, and the two
renderings that are pure functions of a value.

Every other dashboard module reads `LEDGER`, which makes this the leaf of the
package's dependency graph. It imports nothing from `dashboard` itself.

⚠ THE PLOTLY TEMPLATE IS REGISTERED AT IMPORT, DELIBERATELY.

`pio.templates.default = 'ledger'` is process-global and must run at import time,
NOT inside `create_app()`. The chart builders are pure functions that the tests
call with no app at all; registering inside the factory would silently strip
styling from every figure built outside it — the figures would still render, just
with plotly's default look, and nothing would raise.

⚠ AN ERROR PANEL IS NOT AN EMPTY STATE.

`_error_panel` is returned ONLY from an `except`. The designed empty states —
"No data available", "No alerts for this expiry." — are returned on the NORMAL
path when a query yields no rows. The
two are unreachable from each other by construction, and must stay visually
distinct: before this existed, both were an unstyled Div holding a bare string,
so a broken pie and an empty pie looked identical.
"""

import plotly.graph_objects as go
import plotly.io as pio
from dash import html

from market.levels import (
    COMPLETION_PARTIAL, COMPLETION_FULL, INVALIDATION, ENTRY_SIGNAL, RANGE_ENTRY,
)

# ============================================================================
# LEDGER DESIGN SYSTEM — palette tokens
# ============================================================================
LEDGER = {
    'ink_000': '#15110d',
    'ink_050': '#1f1a14',
    'ink_100': '#28221b',
    'ink_200': '#3a342c',
    'ink_300': '#4a4238',
    'ink_400': '#6e655a',
    'ink_500': '#928a7c',
    'ink_700': '#c1baac',
    'ink_800': '#dcd5c8',
    'ink_900': '#f2ede2',
    'bull':    '#7ea88a',
    'bull_bg': 'rgba(126,168,138,0.14)',
    'bear':    '#c26255',
    'bear_bg': 'rgba(194,98,85,0.14)',
    'amber':   '#d4a574',
    'amber_bg':'rgba(212,165,116,0.14)',
    'amber_hot':'#ffb347',
    'violet':  '#a88cc9',
    'teal':    '#8ab4c9',
    'ff_ui':   'Supreme, -apple-system, Helvetica, Arial, sans-serif',
    'ff_mono': '"JetBrains Mono", SFMono-Regular, Menlo, monospace',
    'ff_display':'"Instrument Serif", Georgia, serif',
}

# ============================================================================
# ALERT DISPLAY NAMING — one source for every surface that renders an alert
# ============================================================================
# Stored alert_type -> what the user reads. The marquee, the detail panel's
# Recent Alerts card and the History drawer all read these, so the same alert
# can never read differently depending on where it is shown.
#
# TRADING LANGUAGE, not system vocabulary — changed 2026-08-15. These read
# "THESIS COMPLETED — FULLY", which required knowing what a thesis is and never
# said whether the event was an entry or an exit. A completion IS an exit; say so.
# `hit_trigger_daemon.ALERT_DISPLAY` carries the identical strings for Telegram,
# and NOTHING enforces their agreement except test_the_two_display_maps_agree.
ALERT_DISPLAY = {
    COMPLETION_PARTIAL: "EXIT - PARTIAL",
    COMPLETION_FULL:    "EXIT - COMPLETE",
    INVALIDATION:       "REVERSAL",
    ENTRY_SIGNAL:       "ENTRY",
    RANGE_ENTRY:        "RANGE ENTRY",
}

# alert_type -> (marquee glyph, colour token key)
#
# The glyph carries the TYPE, so the badge does not have to spell it out:
#
#     ▲  an entry            green
#     ‖  a reversal          red
#     ✓  an exit             red when the move is only part done, green when complete
#
# Entry and range entry share one arrow deliberately — both are entries, and the
# tooltip's Type row is what tells them apart. Completions need no arrow of their
# own: the checkmark already says the move is over, and its colour says how far it
# got. The old set (◈ ✦ ▼ ▲ ●) encoded none of this — nothing about ◈ versus ✦
# said which was partial.
_MARQUEE_GLYPH = {
    COMPLETION_PARTIAL: ('✓', 'bear'),
    COMPLETION_FULL:    ('✓', 'bull'),
    INVALIDATION:       ('‖', 'bear'),
    ENTRY_SIGNAL:       ('▲', 'bull'),
    RANGE_ENTRY:        ('▲', 'bull'),
}

# alert_type -> (glyph, resolved colour) for the marquee badges
ALERT_MARQUEE = {k: (glyph, LEDGER[token]) for k, (glyph, token) in _MARQUEE_GLYPH.items()}

# ============================================================================
# Plotly template — registered at IMPORT. See the module docstring.
# ============================================================================
_ledger_template = go.layout.Template()
_ledger_template.layout = go.Layout(
    paper_bgcolor=LEDGER['ink_050'],
    plot_bgcolor=LEDGER['ink_050'],
    font=dict(family=LEDGER['ff_ui'], size=14, color=LEDGER['ink_800']),
    title=dict(font=dict(family=LEDGER['ff_display'], size=20, color=LEDGER['ink_900'])),
    xaxis=dict(
        gridcolor=LEDGER['ink_200'], zerolinecolor=LEDGER['ink_300'],
        linecolor=LEDGER['ink_300'], tickcolor=LEDGER['ink_300'],
        tickfont=dict(family=LEDGER['ff_mono'], size=13, color=LEDGER['ink_700']),
        title=dict(font=dict(family=LEDGER['ff_ui'], size=13, color=LEDGER['ink_500'])),
    ),
    yaxis=dict(
        gridcolor=LEDGER['ink_200'], zerolinecolor=LEDGER['ink_300'],
        linecolor=LEDGER['ink_300'], tickcolor=LEDGER['ink_300'],
        tickfont=dict(family=LEDGER['ff_mono'], size=13, color=LEDGER['ink_700']),
        title=dict(font=dict(family=LEDGER['ff_ui'], size=13, color=LEDGER['ink_500'])),
    ),
    legend=dict(
        bgcolor='rgba(0,0,0,0)',
        bordercolor=LEDGER['ink_200'],
        font=dict(family=LEDGER['ff_ui'], size=13, color=LEDGER['ink_800']),
    ),
    colorway=[LEDGER['amber'], LEDGER['bull'], LEDGER['bear'], LEDGER['violet'],
              LEDGER['teal'], LEDGER['ink_700']],
    hoverlabel=dict(
        bgcolor=LEDGER['ink_100'], bordercolor=LEDGER['ink_300'],
        font=dict(family=LEDGER['ff_mono'], size=11, color=LEDGER['ink_900']),
    ),
    margin=dict(t=30, b=40, l=60, r=30),
)
pio.templates['ledger'] = _ledger_template
pio.templates.default = 'ledger'

# ── Z-index layer scale (documented; higher = closer to the viewer) ──────────
# Rules: an OPEN bottom drawer sits above the detail panel AND its toggle; the
# arrowhead toggle sits above the detail panel but BELOW open drawers (so an open
# drawer covers it). The ledger.css grain overlay (body::before, z 9999) stays on
# top of everything.
Z_DETAIL_PANEL   = 150   # right detail-panel wrapper
Z_DETAIL_TOGGLE  = 160   # arrowhead toggle — above panel, below open drawers
Z_DRAWER         = 300   # History / Overlay drawers


def get_card_style(row_data):
    """
    PCR-driven bull/bear tint for the detail panel's Total OI card.

    Args:
        row_data: the selected row; only 'pcr' is read.

    Returns:
        A style dict — background, border and text colour.

    Took a `card_type` argument until 2026-08-07. Exactly one caller ever passed
    it, always the literal 'total_oi', and the body was a single
    `if card_type == 'total_oi':`. The docstring also claimed any other value
    returned "the neutral base style", which conflated two different results: the
    base style has a grey ink_200 border, while _neutral() uses a translucent
    amber one.
    """
    # Ledger default — dark panel with hairline border; the CSS applies the rest
    base_style = {
        'backgroundColor': LEDGER['ink_050'],
        'padding': '14px 16px',
        'borderRadius': '2px',
        'marginBottom': '10px',
        'border': f"1px solid {LEDGER['ink_200']}",
        'color': LEDGER['ink_800'],
    }

    def _bull_strong():
        base_style['backgroundColor'] = LEDGER['bull_bg']
        base_style['border'] = f"1px solid {LEDGER['bull']}"
        base_style['color'] = LEDGER['bull']

    def _bull_mild():
        base_style['backgroundColor'] = LEDGER['ink_050']
        base_style['border'] = f"1px solid rgba(126,168,138,0.35)"
        base_style['color'] = LEDGER['bull']

    def _bear_strong():
        base_style['backgroundColor'] = LEDGER['bear_bg']
        base_style['border'] = f"1px solid {LEDGER['bear']}"
        base_style['color'] = LEDGER['bear']

    def _bear_mild():
        base_style['backgroundColor'] = LEDGER['ink_050']
        base_style['border'] = f"1px solid rgba(194,98,85,0.35)"
        base_style['color'] = LEDGER['bear']

    def _neutral():
        base_style['backgroundColor'] = LEDGER['ink_050']
        base_style['border'] = f"1px solid {LEDGER['amber_bg']}"
        base_style['color'] = LEDGER['ink_800']

    # Missing, zero and NaN all mean "no usable PCR" and route to neutral.
    #
    # ⚠ NaN NEEDS ITS OWN TEST — `pcr != pcr` is the only way to spot it. It is
    # TRUTHY, so `or 1.0` never caught it, and it then compares False against
    # every threshold below and fell through to the bullish else-branch: a NULL
    # pcr rendered this card with the STRONGEST bull tint it has, green
    # background, border and text, while the PCR row inside that same card read
    # "—". Missing data must not read as a signal, least of all the most
    # confident one.
    #
    # It was latent rather than live when fixed (2026-08-07): no row carried a
    # NaN pcr, and row_data arrives through JSON, where NaN is not
    # representable and becomes None. But that made the bug unreachable THROUGH
    # THE CALLER rather than fixed here — and it would return the moment anyone
    # passed a DataFrame row, which is the obvious thing to do.
    pcr = row_data.get('pcr', 1.0)
    if not pcr or pcr != pcr:          # None / missing / 0 / NaN
        pcr = 1.0

    # HIGH PCR IS BULLISH. Corrected 2026-08-07 — this was inverted, and the card
    # was the only surface in the app that disagreed with everything else:
    #
    #   the GEX reading        PCR > 1 is the traditional bullish/stable signal for India
    #   the market fact        Indian retail SELLS puts, so heavy put OI is
    #                          written by people betting price holds up
    #   wall semantics         put_wall answers "where will drops stop?" — support
    #   the palette itself     PE badges are bull green, CE badges are bear red
    #
    # A put-heavy chain — a thick floor beneath the price — was rendering RED here
    # while every other part of the app showed the same asset's put walls GREEN.
    if pcr > 1.2:       _bull_strong()
    elif pcr > 1.0:     _bull_mild()
    # Float equality, and GENUINELY REACHABLE — measured 3 of 261 live rows on
    # 2026-08-07. Not because a computed ratio lands on exactly 1, but because
    # _build_scores_view_model rounds every float column to 2dp, so any true ratio
    # within 0.005 of 1 arrives here as exactly 1.00.
    #
    # ⚠ KEEP THIS BRANCH. It is the balanced-PCR case AND the destination of the
    # no-data fallback above. Fold it into either neighbour and missing data
    # starts rendering as a direction again.
    elif pcr == 1.0:    _neutral()
    elif pcr >= 0.8:    _bear_mild()
    else:               _bear_strong()

    return base_style


def _error_panel(component: str, exc: BaseException) -> html.Div:
    """
    The ERROR rendering for a component that failed to build. Shared by every
    builder and callback that can fail while producing UI.

    NOT an empty state, and deliberately does not look like one. The designed
    empty states — "No data available", "No alerts for this expiry." — are
    returned on the NORMAL path when a query yields no rows. This is returned ONLY from an `except`. The two are
    unreachable from each other, and now unmistakable on screen: before this,
    both were an unstyled html.Div containing a bare string, so a broken pie and
    an empty pie looked the same.

    The full traceback goes to data/logs/dashboard.log via logger.exception at
    the call site. The type and message are repeated here so an obvious cause
    does not cost a trip to the log.
    """
    return html.Div([
        html.Div("⚠  FAILED TO RENDER", style={
            'fontFamily': LEDGER['ff_mono'], 'fontSize': '11px',
            'letterSpacing': '0.08em', 'color': LEDGER['bear'],
            'fontWeight': 600, 'marginBottom': '4px',
        }),
        html.Div(component, style={
            'fontFamily': LEDGER['ff_ui'], 'fontSize': '12px',
            'color': LEDGER['ink_800'], 'marginBottom': '2px',
        }),
        html.Div(f"{type(exc).__name__}: {exc}", style={
            'fontFamily': LEDGER['ff_mono'], 'fontSize': '10px',
            'color': LEDGER['ink_500'], 'wordBreak': 'break-word',
        }),
    ], style={
        'padding': '12px 14px',
        'backgroundColor': LEDGER['bear_bg'],
        'border': f"1px solid {LEDGER['bear']}",
        'borderRadius': '2px',
    })
