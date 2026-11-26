"""
marquee — the above-the-fold OI-alert ticker.

One badge per (asset, EXPIRY) for the most recent alert in the last 30 minutes.
Collapses to zero height when there is nothing to show.

⚠ TOOLTIPS MUST RENDER OUTSIDE THE MARQUEE'S BOX.

`.qc-marquee-viewport` has `overflow: hidden` plus a `mask-image`, so any tooltip
that is a DESCENDANT of it — a CSS `::after`, a native `title=` — is clipped and
invisible. `dbc.Tooltip` renders in a Popper portal at the document root, which
escapes the clip. The old `data-tooltip` `::after` rules in `assets/ledger.css`
are inert for this reason.

The two scroll-loop copies use namespaced ids (`oi-badge-{a|b}-{i}`) because
duplicate element ids are illegal and each badge needs its own portaled tooltip.
The track pauses on hover, so the badge is stationary while its tooltip shows.

⚠ NO try/except HERE, and none is needed: `reads.get_live_oi_alerts` is two-tier
and returns `[]` on any failure, which this renders as an empty ticker.
"""

from datetime import datetime

import dash_bootstrap_components as dbc
from dash import html

from config.asset_config import get_name_map
from dashboard.theme import LEDGER, ALERT_DISPLAY, ALERT_MARQUEE
from dashboard.format import _badge_expiry
from dashboard.reads import get_live_oi_alerts


def build_oi_live_section():
    """
    Compact bar showing the most recent OI alert per asset AND EXPIRY in the
    last 30 min.

    Tooltips use dbc.Tooltip (Popper portal at the document root) so they escape
    the marquee viewport's overflow:hidden + mask clip. The scroll track pauses on
    hover, so the badge is stationary while its tooltip is shown.
    """
    data = get_live_oi_alerts(minutes=30)
    if not data:
        return html.Div()

    asset_mapping = get_name_map()

    def _badge(d, badge_id):
        """
        `▲ RELIANCE 28Aug` — what happened, to which asset, for which expiry.

        NO SIDE AND NO STRIKE. Those made the badge name a WALL when it is about
        an ASSET, and at scroll speed they are noise. Both live in the tooltip.

        The expiry takes `qc-badge-num` — the class the strike span used to
        carry. Reused rather than orphaned: mono with tabular figures is right
        for the expiry token, and deleting its only user would leave dead CSS.

        No margins here: `.qc-badge` already sets `gap: 5px`, so explicit ones
        compounded with it.
        """
        name = asset_mapping.get(d.get('underlying_symbol'), d.get('symbol') or '?')
        marker, colour = ALERT_MARQUEE.get(d.get('alert_type'), ('●', LEDGER['ink_500']))
        return html.Span([
            html.Span(marker, style={'color': colour}),
            html.Span(name),
            html.Span(_badge_expiry(d.get('expiry')), className="qc-badge-num"),
        ], id=badge_id, className="qc-badge", style={'borderColor': colour})

    def _tip_lines(d):
        """
        The detail the badge cannot carry:

            Type - (EXIT - COMPLETE) | Wall - (Safe)
            Level - (22,775.00)
            Streak - (+1.5) | Time - (14:22)

        ONE PUNCTUATION SCHEME, and no exceptions to it: pipes separate data
        points, a hyphen joins a label to its value, values sit in brackets. No
        dots, and no arrow — `price → CRIT` encoded a relationship in punctuation
        AND showed two numbers where one is wanted. It is now a single `Level`
        data point carrying the CRITICAL LEVEL, which is the threshold price
        actually reached.

        Name and expiry are gone: the badge shows them, and repeating them here
        was the duplication this replaced. Side and strike are gone from the
        marquee surface entirely — a deliberate trade of detail for legibility,
        since the badge is about an asset rather than a wall.

        The Type row stays even though the glyph encodes it, because entry and
        range entry deliberately share one arrow — without it those two are
        indistinguishable anywhere on this surface.

        Multi-line tooltip children: `dbc.Tooltip` renders component children and
        `html.Br()` produces real breaks — a "\\n" inside a plain string is inert.
        Every field is guarded, and a field with no value drops its whole pair
        rather than printing a blank, so a reversal (no wall, no level, no
        conviction) renders short instead of padded with dashes.
        """
        def pair(label, value):
            return f"{label} - ({value})" if value is not None else None

        def line(*parts):
            kept = [p for p in parts if p]
            return " | ".join(kept) if kept else None

        try:
            tstr = datetime.fromisoformat(d['timestamp']).strftime("%H:%M")
        except (ValueError, TypeError, KeyError):
            tstr = (d.get('timestamp') or '')[11:16] or None

        atype = d.get('alert_type')
        display = ALERT_DISPLAY.get(atype) or (str(atype).upper() if atype else None)
        wall = (d.get('label') or '').title() or None
        crit = d.get('critical_level')
        conv = d.get('conviction')

        lines = [
            line(pair('Type', display), pair('Wall', wall)),
            line(pair('Level', f"{crit:,.2f}" if crit is not None else None)),
            # `conviction` is the NET STREAK — the two sides' signed streaks
            # averaged — so it is labelled as such (2026-11-14).
            line(pair('Streak', f"{conv:+.1f}" if conv is not None else None),
                 pair('Time', tstr)),
        ]

        out = []
        for i, text in enumerate([l for l in lines if l]):
            if i:
                out.append(html.Br())
            out.append(text)
        return out

    # Two copies for the seamless scroll loop; each copy gets unique badge ids so
    # the per-badge portaled tooltips stay valid (duplicate ids would be illegal).
    track, tooltips = [], []
    for copy in ('a', 'b'):
        for i, d in enumerate(data):
            bid = f"oi-badge-{copy}-{i}"
            track.append(_badge(d, bid))
            tooltips.append(dbc.Tooltip(
                _tip_lines(d), target=bid, placement='top',
                className='qc-marquee-tip',
            ))

    return html.Div([
        html.Span("OI ALERTS", className="qc-live-label"),
        html.Div(
            html.Div(track, className="qc-marquee-track",
                     style={'--mq-dur': f'{max(4, len(data) * 4)}s'}),
            className="qc-marquee-viewport",
        ),
        *tooltips,
    ], className="qc-marquee")
