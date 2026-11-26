"""
panel — the right-hand detail panel and its cards.

`create_detail_panel` builds the whole thing and calls the three cards below it:
Recent Alerts, GEX Proximity and IV Analysis. The Conviction and Total OI cards
are built inline, because neither is used anywhere else.

⚠ THE PANEL'S ROW COMES FROM THE TABLE, NOT FROM A QUERY.

`update_detail_panel` passes the already-fetched table row, keyed on
`underlying_symbol_raw` AND `expiry_raw` — both, because there is one row per
(instrument, EXPIRY) and matching on symbol alone silently returns whichever
expiry sorted first, rendering another expiry's walls under the right asset name.
Only the header spot price, the GEX card, the IV card and Recent Alerts read a
database; those are fresh, the rest is up to 30 s old. That mix is deliberate.

`_off_label` renders a wall's distance from the price — `3` -> `' (ATM+3)'`,
leading space, parenthesised — and trails the strike inside the Total OI grid cell.
"""

import pandas as pd
from dash import html

from market import bias
from market import iv_rules
from market.strikes import format_strike
from dashboard.theme import (
    LEDGER, ALERT_DISPLAY, ALERT_MARQUEE, get_card_style,
)
from dashboard.format import format_indian_number
from dashboard.selectors import TIER_PILLS, _iv_alert, _tiered
from dashboard.reads import (
    get_asset_recent_alerts, get_detail_gex_bundle, get_latest_gex_signals,
    get_latest_iv_signal,
)


def _create_recent_alerts_card(underlying_symbol, expiry):
    alerts = get_asset_recent_alerts(underlying_symbol, expiry)
    card_style = {
        'backgroundColor': LEDGER['ink_050'], 'padding': '10px 14px',
        'borderRadius': '2px', 'marginBottom': '10px',
        'border': f"1px solid {LEDGER['ink_200']}",
    }
    header = html.H5("Recent Alerts", style={'marginBottom': '8px', 'fontSize': '13px'})
    if not alerts:
        return html.Div([
            header,
            html.P("No alerts for this expiry.", style={
                'fontSize': '11px', 'color': LEDGER['ink_500'],
                'fontStyle': 'italic', 'margin': '0'})
        ], style=card_style)

    rows = []
    for a in alerts:
        atype  = a.get('alert_type', '')
        marker, color = ALERT_MARQUEE.get(atype, ('●', LEDGER['ink_500']))
        label  = (a.get('label') or '').upper()
        side   = (a.get('side')  or '').upper()
        strike = a.get('strike')
        # `price` is deliberately not read: the surface carries the critical
        # LEVEL that was reached, not where price happened to be.
        crit   = a.get('critical_level')
        conv   = a.get('conviction')
        try:
            ts = pd.to_datetime(a['timestamp']).strftime('%H:%M')
        except Exception:
            ts = '—'
        # Same punctuation scheme as the marquee tooltip: pipes separate data
        # points, a hyphen joins a label to its value, values in brackets. No
        # dots and no arrow. The two surfaces render the same alerts and already
        # share the glyph map — punctuating them differently would make one alert
        # read two ways depending on where it was seen.
        #
        # A field with no value drops its whole pair rather than printing a
        # blank, so a reversal renders short instead of padded with dashes.
        parts = [f"Time - ({ts})",
                 f"Type - ({ALERT_DISPLAY.get(atype, atype)})"]
        if side:
            parts.append(f"Side - ({side})")
        if strike is not None:
            parts.append(f"Strike - ({format_strike(strike, grouped=True)})")
        if label:
            parts.append(f"Wall - ({label})")
        if crit is not None:
            parts.append(f"Level - ({crit:,.2f})")
        if conv is not None:
            parts.append(f"Streak - ({conv:+.1f})")
        text = " | ".join(parts)
        rows.append(html.Div([
            html.Span(f"{marker} ", style={'color': color, 'fontWeight': 700}),
            html.Span(text, style={'color': LEDGER['ink_800']}),
        ], style={
            'fontSize': '11px', 'fontFamily': LEDGER['ff_mono'],
            'padding': '2px 0', 'lineHeight': '1.4',
            'borderBottom': f"1px solid {LEDGER['ink_100']}",
        }))

    return html.Div([header] + rows, style=card_style)


def create_detail_panel(row_data):
    """Create detail panel content for selected row."""
    if not row_data:
        return []

    asset = row_data.get('Asset', 'Unknown')
    underlying_symbol_raw = row_data.get('underlying_symbol_raw', '')
    expiry_raw = row_data.get('expiry_raw', '')

    _spot_price, _gex_signals = get_detail_gex_bundle(underlying_symbol_raw, expiry_raw)
    _spot_str = f"{_spot_price:,.2f}" if _spot_price else "—"

    # ── Conviction card helpers ────────────────────────────────────────────────
    combined_conv   = row_data.get('combined_conviction')
    call_conv       = row_data.get('call_conviction')
    put_conv        = row_data.get('put_conviction')
    call_streak     = row_data.get('call_streak')
    put_streak      = row_data.get('put_streak')
    # Trading-day counts, stored as measurements (2026-11-14). The per-side
    # counts are hidden table columns; DTE is the table's own visible column.
    call_since      = row_data.get('call_days_since_shift')
    put_since       = row_data.get('put_days_since_shift')
    dte             = row_data.get('DTE')

    def _v(v, fmt='.2f'):
        return '—' if (v is None or (isinstance(v, float) and v != v)) else format(v, fmt)

    def _days(v):
        # A NULL count arrives as None (JSON) or NaN (pandas widened the integer
        # column); a real one may arrive as 3.0. Render `3`, never `3.0`.
        return '—' if (v is None or (isinstance(v, float) and v != v)) else f"{int(v)}"

    def _streak_sign(conv, streak):
        if streak is None: return '—'
        s = int(streak)
        if conv is None or conv == 0: return str(s)
        return f"+{s}" if conv > 0 else f"-{s}"

    # Sign only, via the shared rule — the same one the table column and row tints
    # use. The old ±3 mid-tone borders are gone with the strength bands.
    _direction = bias.categorize_conviction(combined_conv)
    if _direction == bias.BULLISH:
        badge_text, badge_color = 'BULL', LEDGER['bull']
        conv_border = f"1px solid {LEDGER['bull']}"
    elif _direction == bias.BEARISH:
        badge_text, badge_color = 'BEAR', LEDGER['bear']
        conv_border = f"1px solid {LEDGER['bear']}"
    else:
        badge_text, badge_color = 'NEUTRAL', LEDGER['ink_500']
        conv_border = f"1px solid {LEDGER['ink_200']}"

    _row_style = {'display': 'flex', 'justifyContent': 'space-between',
                  'marginBottom': '5px', 'fontSize': '12px',
                  'fontFamily': LEDGER['ff_mono']}
    _label_style = {'color': LEDGER['ink_500'], 'fontSize': '10px',
                    'letterSpacing': '0.12em', 'fontFamily': LEDGER['ff_ui'],
                    'fontWeight': 600}
    _val_style = {'color': LEDGER['ink_900']}

    def _kv(label, value):
        return html.Div([
            html.Span(label, style=_label_style),
            html.Span(value, style=_val_style),
        ], style=_row_style)

    def _hairline(text):
        return html.Div([
            html.Div(style={'flex': '1', 'height': '1px', 'backgroundColor': LEDGER['ink_200']}),
            html.Span(text, style={'fontSize': '9px', 'letterSpacing': '0.2em',
                                   'color': LEDGER['ink_500'], 'margin': '0 8px',
                                   'fontFamily': LEDGER['ff_ui'], 'fontWeight': 600}),
            html.Div(style={'flex': '1', 'height': '1px', 'backgroundColor': LEDGER['ink_200']}),
        ], style={'display': 'flex', 'alignItems': 'center', 'margin': '10px 0 8px 0'})

    conviction_card = html.Div([
        html.Div([
            html.Span("CONVICTION", style={
                'fontSize': '10px', 'letterSpacing': '0.2em',
                'color': LEDGER['ink_500'], 'fontFamily': LEDGER['ff_ui'], 'fontWeight': 600,
            }),
            html.Span([
                html.Span(badge_text, style={'color': badge_color, 'fontWeight': 700,
                                             'fontFamily': LEDGER['ff_ui'], 'fontSize': '11px',
                                             'letterSpacing': '0.14em'}),
                html.Span(f"  {_v(combined_conv, '+.1f')}", style={'color': badge_color,
                                                            'fontFamily': LEDGER['ff_mono'],
                                                            'fontSize': '14px'}),
            ]),
        ], style={'display': 'flex', 'justifyContent': 'space-between',
                  'alignItems': 'center', 'marginBottom': '10px'}),

        # CE and PE side by side so the two sides can be compared across, not down.
        # STREAK is the side's signed streak — which IS its conviction since
        # 2026-11-14, so the former CONV and CONF rows said the same thing twice.
        # SINCE is trading days since that side's wall last moved — 0 today, '—'
        # with no live thesis; it replaced FRESH and SCORE the same day.
        html.Div([
            html.Div([
                _hairline("CE"),
                _kv("STREAK", _streak_sign(call_conv, call_streak)),
                _kv("SINCE", _days(call_since)),
            ], style={'flex': '1', 'minWidth': '0'}),
            html.Div([
                _hairline("PE"),
                _kv("STREAK", _streak_sign(put_conv, put_streak)),
                _kv("SINCE", _days(put_since)),
            ], style={'flex': '1', 'minWidth': '0'}),
        ], style={'display': 'flex', 'gap': '16px'}),

        _hairline("COMPOSITE"),
        _kv("DTE", _days(dte)),

    ], style={
        'backgroundColor': LEDGER['ink_050'], 'padding': '14px 16px',
        'borderRadius': '2px', 'marginBottom': '10px',
        'border': conv_border, 'color': LEDGER['ink_800'],
    })

    # ── Total OI card ──────────────────────────────────────────────────────────
    total_call_oi   = row_data.get('total_call_oi', 0) or 0
    total_put_oi    = row_data.get('total_put_oi', 0) or 0
    call_1st_strike = row_data.get('call_highest_strike', 0) or 0
    call_2nd_strike = row_data.get('call_second_highest_strike', 0) or 0
    put_1st_strike  = row_data.get('put_highest_strike', 0) or 0
    put_2nd_strike  = row_data.get('put_second_highest_strike', 0) or 0
    call_1st_off    = row_data.get('call_1st_offset')
    call_2nd_off    = row_data.get('call_2nd_offset')
    put_1st_off     = row_data.get('put_1st_offset')
    put_2nd_off     = row_data.get('put_2nd_offset')
    call_ratio_val  = row_data.get('call_ratio')
    put_ratio_val   = row_data.get('put_ratio')

    def _off_label(off):
        if off is None: return ''
        off = int(off)
        return f" (ATM{'+' if off >= 0 else ''}{off})"

    # ── Total OI grid: CE / PE columns, wall rows ──────────────────────────────
    _toi_row = {'display': 'flex', 'alignItems': 'baseline', 'margin': '3px 0'}
    _toi_label = {'flex': '1', 'fontSize': '10px', 'color': LEDGER['ink_500'],
                  'letterSpacing': '0.12em', 'textTransform': 'uppercase',
                  'fontFamily': LEDGER['ff_ui'], 'fontWeight': 600}
    _toi_head = {'flex': '1.6', 'fontSize': '10px', 'color': LEDGER['ink_400'],
                 'letterSpacing': '0.16em', 'fontFamily': LEDGER['ff_ui'],
                 'fontWeight': 700, 'textAlign': 'right'}
    _toi_val = {'flex': '1.6', 'fontSize': '12px', 'color': LEDGER['ink_900'],
                'fontFamily': LEDGER['ff_mono'], 'fontVariantNumeric': 'tabular-nums',
                'textAlign': 'right'}

    def _toi_strike(strike, off):
        """Strike as the primary value, ATM offset as a muted trailing span."""
        if not strike:
            return html.Div("—", style={**_toi_val, 'color': LEDGER['ink_500']})
        return html.Div([
            html.Span(format_strike(strike)),
            html.Span(_off_label(off), style={'fontSize': '10px',
                                              'color': LEDGER['ink_500']}),
        ], style=_toi_val)

    def _toi_ratio(val):
        """The 2nd/1st wall ratio — how close the second wall is to the first."""
        if val is None:
            return html.Div("—", style={**_toi_val, 'fontSize': '11px',
                                        'color': LEDGER['ink_500']})
        return html.Div(f"{val:.2f}", style={
            **_toi_val, 'fontSize': '11px',
            'color': LEDGER['bull'] if val >= 0.75 else LEDGER['ink_500']})

    return [
        html.Div([
            html.H4(asset.replace("\n", " · ") if isinstance(asset, str) else asset),
            html.Span(_spot_str, className="qc-spot-inline"),
        ], className="qc-detail-header"),

        # Recent Alerts Card
        _create_recent_alerts_card(underlying_symbol_raw, expiry_raw),

        # Conviction Card
        conviction_card,

        # Total OI Card — 2x2 grid: CE / PE as columns, 1st / 2nd wall as rows, so
        # the call and put strikes line up vertically and can be compared by eye.
        html.Div([
            html.H5("Total OI", style={'fontSize': '14px', 'marginBottom': '10px'}),
            html.Div([
                html.Div(style={'flex': '1'}),
                html.Div("CE", style=_toi_head),
                html.Div("PE", style=_toi_head),
            ], style=_toi_row),
            html.Div([
                html.Div("OI", style=_toi_label),
                html.Div(format_indian_number(total_call_oi), style=_toi_val),
                html.Div(format_indian_number(total_put_oi), style=_toi_val),
            ], style=_toi_row),
            html.Div([
                html.Div("1st", style=_toi_label),
                _toi_strike(call_1st_strike, call_1st_off),
                _toi_strike(put_1st_strike, put_1st_off),
            ], style=_toi_row),
            html.Div([
                html.Div("2nd", style=_toi_label),
                _toi_strike(call_2nd_strike, call_2nd_off),
                _toi_strike(put_2nd_strike, put_2nd_off),
            ], style=_toi_row),
            html.Div([
                html.Div("Ratio", style=_toi_label),
                _toi_ratio(call_ratio_val),
                _toi_ratio(put_ratio_val),
            ], style=_toi_row),
        ], style=get_card_style(row_data)),

        # GEX Proximity Card
        _create_gex_card(row_data, gex_signals=_gex_signals),

        # IV Analysis Card
        _create_iv_card(row_data),

        # Bottom spacer — lets the last card scroll clear of the fixed bottom drawers
        # (the History / Overlay header, 0–40px, overlaps the panel's edge).
        html.Div(style={'height': '56px'}),
    ]


def _create_gex_card(row_data, gex_signals=None):
    """Create gamma metrics card for the detail panel (Perfiliev unified pipeline).

    Renders four sections: Absolute Gamma top-3, Call Wall, Put Wall, Zero Gamma.
    """
    if gex_signals is None:
        underlying_symbol = row_data.get('underlying_symbol_raw', '')
        expiry = row_data.get('expiry_raw', '')
        if not underlying_symbol or not expiry:
            return html.Div()
        gex_signals = get_latest_gex_signals(underlying_symbol, expiry)

    if not gex_signals:
        return html.Div([
            html.H5("Gamma Metrics"),
            html.P("No data", style={'fontStyle': 'italic', 'color': LEDGER['ink_500']})
        ], style={
            'backgroundColor': LEDGER['ink_050'], 'padding': '14px 16px',
            'borderRadius': '2px', 'marginBottom': '10px',
            'border': f"1px solid {LEDGER['ink_200']}",
        })

    abs_rows = [s for s in gex_signals if s['metric_type'] == 'abs_gamma']
    abs_rows.sort(key=lambda r: r['rank'])
    call_wall = next((s for s in gex_signals if s['metric_type'] == 'call_wall'), None)
    put_wall = next((s for s in gex_signals if s['metric_type'] == 'put_wall'), None)
    zero_gamma = next((s for s in gex_signals if s['metric_type'] == 'zero_gamma'), None)

    # ----- Absolute Gamma section -----
    abs_lines = []
    rank1_strike = None
    in_pinning_zone = False
    for r in abs_rows:
        dist = r['distance_pct']
        direction = "above" if (r['distance_absolute'] or 0) < 0 else "below"
        gex_fmt = format_indian_number(r['metric_value'])
        if r['rank'] == 1:
            rank1_strike = r['strike_price']
            in_pinning_zone = dist is not None and dist < 0.2
        line_color = LEDGER['amber_hot'] if (r['rank'] == 1 and in_pinning_zone) else LEDGER['ink_800']
        abs_lines.append(html.P(
            f"#{r['rank']}  {format_strike(r['strike_price'])}  ({dist:.2f}% {direction})  ·  {gex_fmt}",
            style={'color': line_color}
        ))

    # Pinning zone band
    if rank1_strike is not None:
        pin_lower = rank1_strike * 0.998
        pin_upper = rank1_strike * 1.002
        if in_pinning_zone:
            pin_style = {'fontWeight': 'bold', 'color': LEDGER['amber_hot'], 'letterSpacing': '0.04em'}
        else:
            pin_style = {'color': LEDGER['ink_500'], 'fontStyle': 'italic'}
        abs_lines.append(html.P(
            f"Pinning zone   {pin_lower:,.2f} – {pin_upper:,.2f}",
            style=pin_style
        ))

    # ----- Call/Put wall lines -----
    def _wall_line(label, sig, color):
        if sig is None or sig['strike_price'] is None:
            return html.P(f"{label}: N/A", style={'color': LEDGER['ink_500']})
        dist = sig['distance_pct']
        direction = "above" if (sig['distance_absolute'] or 0) < 0 else "below"
        val = format_indian_number(sig['metric_value'])
        return html.P([
            html.Span(f"{label} ", style={'color': LEDGER['ink_500'], 'fontFamily': LEDGER['ff_ui'],
                                           'fontSize': '10px', 'textTransform': 'uppercase',
                                           'letterSpacing': '0.12em'}),
            html.Span(f"{format_strike(sig['strike_price'])}  ({dist:.2f}% {direction})  ·  {val}",
                      style={'color': color}),
        ])

    # ----- Zero gamma line -----
    if zero_gamma is not None:
        regime = zero_gamma.get('regime') or 'NEUTRAL'
        if regime == 'MONOTONIC' or zero_gamma['strike_price'] is None:
            zg_color = LEDGER['ink_500']
            zg_text = "Zero Gamma  —  no flip in current strike range"
        else:
            if regime == 'POSITIVE':
                zg_color = LEDGER['bull']
                regime_text = "POSITIVE · stabilizing"
            elif regime == 'NEGATIVE':
                zg_color = LEDGER['bear']
                regime_text = "NEGATIVE · destabilizing"
            else:
                zg_color = LEDGER['ink_500']
                regime_text = regime
            dist = zero_gamma['distance_pct']
            direction = "above" if (zero_gamma['distance_absolute'] or 0) < 0 else "below"
            zg_text = f"Zero Gamma   {format_strike(zero_gamma['strike_price'])}  ({dist:.2f}% {direction})  [{regime_text}]"
        zg_node = html.P(zg_text, style={'color': zg_color, 'marginTop': '4px'})
    else:
        zg_node = html.P("Zero Gamma: N/A", style={'color': LEDGER['ink_500']})

    # ----- Card chrome -----
    card_class = "qc-pinning" if in_pinning_zone else ""
    if in_pinning_zone:
        title = ["Gamma Metrics", html.Span(
            "  ⚡ PINNING ZONE",
            style={'fontSize': '9px', 'fontWeight': 'bold', 'color': LEDGER['amber_hot'],
                   'marginLeft': '6px', 'letterSpacing': '0.16em',
                   'textShadow': f"0 0 8px {LEDGER['amber_hot']}"}
        )]
        bg_color = 'transparent'
    else:
        title = "Gamma Metrics"
        bg_color = LEDGER['ink_050']

    return html.Div([
        html.H5(title),
        html.P("Absolute Gamma (pinning magnet)",
               style={'fontSize': '9px', 'color': LEDGER['ink_500'], 'textTransform': 'uppercase',
                      'letterSpacing': '0.16em', 'fontFamily': LEDGER['ff_ui'], 'fontWeight': 600,
                      'margin': '6px 0 4px 0'}),
        html.Div(abs_lines),
        html.Hr(),
        _wall_line("Call Wall", call_wall, LEDGER['bull']),
        _wall_line("Put Wall ", put_wall, LEDGER['bear']),
        html.Hr(),
        zg_node,
    ], className=card_class, style={
        'backgroundColor': bg_color, 'padding': '14px 16px',
        'borderRadius': '2px', 'marginBottom': '10px',
        'border': f"1px solid {LEDGER['ink_200']}",
    })


def _create_iv_card(row_data):
    """Create IV analysis card for the detail panel — per-side call/put display"""
    underlying_symbol = row_data.get('underlying_symbol_raw', '')
    expiry = row_data.get('expiry_raw', '')

    if not underlying_symbol or not expiry:
        return html.Div()

    iv_signal = get_latest_iv_signal(underlying_symbol, expiry)

    card_base_style = {
        'backgroundColor': LEDGER['ink_050'], 'color': LEDGER['ink_800'],
        'padding': '14px 16px', 'borderRadius': '2px', 'marginBottom': '10px',
        'border': f"1px solid {LEDGER['ink_200']}",
    }

    if not iv_signal:
        return html.Div([
            html.H5("IV Analysis"),
            html.P("No data", style={'fontSize': '12px', 'color': LEDGER['ink_500'],
                                     'fontStyle': 'italic', 'margin': '4px 0 0 0'})
        ], style=card_base_style)

    call_iv = iv_signal.get('call_iv')
    put_iv = iv_signal.get('put_iv')
    # Generated, so a window added to RV_WINDOWS appears here automatically.
    rv_by_window = {w: iv_signal.get(f'rv_{w}') for w in iv_rules.RV_WINDOWS}
    call_count = iv_signal.get('call_option_count')
    put_count = iv_signal.get('put_option_count')
    # The eight VoVol locals are gone — the rows are built from the tier list
    # further down, so a tier added there appears here without eight more lines.

    # ⚠ NO CARD TINT ANY MORE — deliberate, not an oversight.
    #
    # The tint used to read `call_alert_daily or put_alert_daily`, which assumed
    # ONE alert per side. The calculator now stores a z at every lookback tier
    # and picks no winner, so there is no single category to colour the card
    # with. Choosing a designated tier just for the tint would put the
    # single-winner decision back, in the one place nobody would look for it —
    # and the per-tier rows below already show the whole picture.
    card_style = card_base_style

    def _side_badge(alert_val):
        if alert_val == 'OVERPRICED':
            return html.Span(alert_val, style={
                'fontSize': '9px', 'fontWeight': 700, 'padding': '2px 7px',
                'borderRadius': '2px', 'backgroundColor': LEDGER['bear'],
                'color': LEDGER['ink_000'], 'letterSpacing': '0.12em',
                'fontFamily': LEDGER['ff_ui']})
        elif alert_val == 'UNDERPRICED':
            return html.Span(alert_val, style={
                'fontSize': '9px', 'fontWeight': 700, 'padding': '2px 7px',
                'borderRadius': '2px', 'backgroundColor': LEDGER['bull'],
                'color': LEDGER['ink_000'], 'letterSpacing': '0.12em',
                'fontFamily': LEDGER['ff_ui']})
        return html.Span("NEUTRAL", style={
            'fontSize': '9px', 'padding': '2px 7px', 'borderRadius': '2px',
            'backgroundColor': 'transparent', 'color': LEDGER['ink_500'],
            'border': f"1px solid {LEDGER['ink_300']}",
            'letterSpacing': '0.12em', 'fontFamily': LEDGER['ff_ui']})

    def _mode_row(mode_label, alert_val, conf):
        parts = [
            html.Span(f"{mode_label}", style={
                'fontSize': '10px', 'color': LEDGER['ink_500'], 'marginRight': '8px',
                'textTransform': 'uppercase', 'letterSpacing': '0.14em',
                'fontFamily': LEDGER['ff_ui'], 'fontWeight': 600,
                'display': 'inline-block', 'minWidth': '48px'}),
            _side_badge(alert_val),
        ]
        if conf:
            parts.append(html.Span(f" · {conf}", style={
                'fontSize': '10px', 'color': LEDGER['ink_700'],
                'fontFamily': LEDGER['ff_mono'], 'marginLeft': '4px'}))
        return html.Div(parts, style={'margin': '3px 0 3px 4px',
                                      'display': 'flex', 'alignItems': 'center'})

    def _side_section(label, iv, side_key, count):
        """
        One side's header, then ONE ROW PER TIER that has a reading.

        The calculator stores a z at every lookback tier and picks no winner, so
        the card shows all of them — the same shape it already uses for the four
        RV windows and the four VoVol tiers, and the reason it needs no
        tier-store wiring: showing everything is cheaper than rebuilding the
        whole detail panel on every tier click.

        Only tiers with a value are rendered, with a muted count of the rest.
        A tier is inert until its lookback fills, so printing four dashes through
        the entire cold-start period would say nothing.
        """
        if iv is None:
            return html.Div([
                html.Span(f"{label} ", style={
                    'fontFamily': LEDGER['ff_display'], 'fontStyle': 'italic',
                    'fontSize': '15px', 'color': LEDGER['ink_900']}),
                html.Span("N/A", style={'fontSize': '12px', 'color': LEDGER['ink_500'],
                                        'fontFamily': LEDGER['ff_mono']})
            ], style={'margin': '8px 0 4px 0'})

        header_parts = [
            html.Span(f"{label}", style={
                'fontFamily': LEDGER['ff_display'], 'fontStyle': 'italic',
                'fontSize': '16px', 'color': LEDGER['ink_900'], 'marginRight': '8px'}),
            html.Span(f"{iv:.1f}%", style={
                'fontSize': '13px', 'fontFamily': LEDGER['ff_mono'],
                'color': LEDGER['ink_900']}),
        ]
        if count:
            header_parts.append(html.Span(f"  n={count}", style={
                'fontSize': '10px', 'color': LEDGER['ink_500'],
                'fontFamily': LEDGER['ff_mono'], 'marginLeft': '6px'}))

        # ⚠ NAMES THE AXIS THE ROWS BELOW ARE INDEXED BY — do not drop it.
        #
        # Those rows read `22d`, `90d`; the Realized Vol section below reads
        # `RV (25d)`. Three quantities on this card wear a `d` suffix and only
        # two of them are the same axis:
        #
        #   lookback tier  depth of HISTORY, in daily observations   these rows
        #   RV window      length of the RETURN sample               RV rows
        #   CM tenor       trading days to EXPIRY                    what IV means
        #
        # The tenor moved 22 -> 25 and the tier set did not, which is exactly
        # why they now disagree on screen. Right-aligned via `marginLeft: auto`
        # in the header's flex row, so it reads as a column label rather than as
        # another number beside the IV.
        header_parts.append(html.Span("by lookback", style={
            'fontSize': '9px', 'color': LEDGER['ink_400'],
            'textTransform': 'uppercase', 'letterSpacing': '0.10em',
            'fontFamily': LEDGER['ff_ui'], 'fontWeight': 700,
            'marginLeft': 'auto'}))

        rows, pending = [], 0
        for t in TIER_PILLS:                       # ascending, as the pills read
            alert_val, conf = _iv_alert(iv_signal, side_key, t)
            if iv_signal.get(_tiered(f'{side_key}_z', t)) is None:
                pending += 1
                continue
            rows.append(_mode_row(f"{t}d", alert_val, conf))

        # _pending_note is defined below; resolved at call time, and reused
        # rather than duplicated so the three sections phrase it identically.
        return html.Div([
            html.Div(header_parts, style={'margin': '8px 0 4px 0',
                                          'display': 'flex', 'alignItems': 'baseline'}),
            *rows,
            _pending_note(pending),
        ])

    def _rv_row(label, rv_val):
        text = f"{rv_val:.1f}%" if rv_val is not None else "—"
        return html.Div([
            html.Span(label, style={
                'fontSize': '10px', 'color': LEDGER['ink_500'], 'marginRight': '8px',
                'textTransform': 'uppercase', 'letterSpacing': '0.10em',
                'fontFamily': LEDGER['ff_ui'], 'fontWeight': 600,
                'display': 'inline-block', 'minWidth': '68px'}),
            html.Span(text, style={
                'fontSize': '11px', 'fontFamily': LEDGER['ff_mono'],
                'color': LEDGER['ink_700']}),
        ], style={'margin': '2px 0 2px 4px', 'display': 'flex', 'alignItems': 'center'})

    def _vvol_row(label, ce_val, pe_val):
        # x100 for the same reason as the VVol chart: the stored value is
        # std(delta log IV), a proportional daily change, so 0.186 renders as
        # 18.6% of the IV level per day.
        ce_text = f"CE  {ce_val * 100:.1f}%" if ce_val is not None else "CE  —"
        pe_text = f"PE  {pe_val * 100:.1f}%" if pe_val is not None else "PE  —"
        return html.Div([
            html.Span(label, style={
                'fontSize': '10px', 'color': LEDGER['ink_500'], 'marginRight': '8px',
                'textTransform': 'uppercase', 'letterSpacing': '0.10em',
                'fontFamily': LEDGER['ff_ui'], 'fontWeight': 600,
                'display': 'inline-block', 'minWidth': '68px'}),
            html.Span(ce_text, style={
                'fontSize': '11px', 'fontFamily': LEDGER['ff_mono'],
                'color': LEDGER['ink_700'], 'marginRight': '14px'}),
            html.Span(pe_text, style={
                'fontSize': '11px', 'fontFamily': LEDGER['ff_mono'],
                'color': LEDGER['ink_700']}),
        ], style={'margin': '2px 0 2px 4px', 'display': 'flex', 'alignItems': 'center'})

    def _pending_note(n):
        """A tier is inert until its lookback fills. Say so rather than showing dashes."""
        if not n:
            return html.Div()
        return html.Div(f"{n} tier{'s' if n > 1 else ''} still accumulating", style={
            'fontSize': '9px', 'color': LEDGER['ink_400'], 'fontStyle': 'italic',
            'fontFamily': LEDGER['ff_ui'], 'margin': '3px 0 0 4px'})

    # Show only tiers that have a value; count the rest instead of printing dashes.
    #
    # Both lists are GENERATED, and from DIFFERENT sources on purpose. RV rows
    # follow RV_WINDOWS, whose shortest entry is the CM tenor. VoVol rows follow
    # the lookback tiers, which are depths of history over the IV series and
    # contain no RV at all — so `RV (25d)` sits beside `22d` VoVol and both are
    # right. Ascending, to read the same way as the pills.
    rv_tiers = [(f"RV ({w}d)", rv_by_window.get(w))
                for w in sorted(iv_rules.RV_WINDOWS)]
    rv_live = [(lbl, v) for lbl, v in rv_tiers if v is not None]

    vvol_tiers = [(f"{t}d",
                   iv_signal.get(f'call_vvol_{t}'),
                   iv_signal.get(f'put_vvol_{t}'))
                  for t in TIER_PILLS]
    vvol_live = [t for t in vvol_tiers if t[1] is not None or t[2] is not None]

    def _section(title, rows, pending):
        return html.Div([
            html.Span(title, style={
                'fontSize': '10px', 'color': LEDGER['ink_400'], 'letterSpacing': '0.10em',
                'textTransform': 'uppercase', 'fontFamily': LEDGER['ff_ui'],
                'fontWeight': 700, 'display': 'block', 'marginBottom': '3px'}),
            *rows,
            _pending_note(pending),
        ], style={'padding': '4px 0 6px 0'})

    return html.Div([
        html.H5("IV Analysis"),
        _side_section("CE", call_iv, 'call', call_count),
        html.Div(style={'height': '1px', 'backgroundColor': LEDGER['ink_200'],
                        'margin': '6px 0'}),
        _side_section("PE", put_iv, 'put', put_count),
        html.Div(style={'height': '1px', 'backgroundColor': LEDGER['ink_200'],
                        'margin': '6px 0'}),
        _section("Realized Vol · by RV window",
                 [_rv_row(lbl, v) for lbl, v in rv_live],
                 len(rv_tiers) - len(rv_live)),
        html.Div(style={'height': '1px', 'backgroundColor': LEDGER['ink_200'],
                        'margin': '2px 0 6px 0'}),
        _section("VoVol (% of IV / day) · by lookback",
                 [_vvol_row(lbl, ce, pe) for lbl, ce, pe in vvol_live],
                 len(vvol_tiers) - len(vvol_live)),
    ], style=card_style)
