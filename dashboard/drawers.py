"""
drawers — the two fixed bottom drawers.

    History   left 50%,  z 300   — theses, shifts and alerts for one asset+expiry
    Overlay   right 50%, z 300   — Price+GEX / IV-RV / VoVol charts

⚠ CONTENT IS BUILT FOR A CLOSED DRAWER, ON PURPOSE.

Neither gates its content on being open: selecting an asset builds both whether
or not either is visible. That cost
buys a requirement — opening a drawer is INSTANT. Gating would show an empty box
until a render fired, so it would need a render-on-open trigger, trading instant
for a visible build every time. Rejected explicitly 2026-08-07; frozen by
`test_guard_does_not_depend_on_the_drawer_being_open`.

────────────────────────────────────────────────────────────────────────────────
HISTORY DRAWER
────────────────────────────────────────────────────────────────────────────────

⚠ `history_load_from_db` HAS EXACTLY THREE OUTCOMES: complete, genuinely empty,
or visibly failed. NEVER partial.

It builds four collections incrementally. Both handlers used to fall through to
the return, so a failure after the shifts loaded but before the alerts handed
back a full wall-shift timeline with ZERO alerts — which the drawer renders as a
complete history in which nothing ever alerted. In this system that is a
meaningful claim: the thesis built but the move never completed. Plausible,
false, and unmarked.

So: `sqlite3.OperationalError` returns EMPTY (note `open_sides` is a **set**),
and there is NO broad `except` — a defect propagates to
`build_history_section_content`, which logs the traceback and renders the error
panel. Both halves look removable and are not.

⚠ THE HELPERS BELOW DELIBERATELY DO NOT CATCH, for the same reason as
`charts.py`'s: every fallback they used to have was ALSO a legitimate result —
zeros from `history_calculate_trading_days` is what an asset with no activity
genuinely shows, `[]` from `history_merge_events` is what an asset with no shifts
genuinely merges to, and `history_format_event_string` returned the literal
string "Error formatting event" which was then RENDERED as a timeline row:
visible, but a dead end with no traceback and no indication which event.

The INNER bare `except:` clauses stay. They are parse-or-slice fallbacks for a
timestamp that is not ISO, not broad catches.

⚠ ALERT COUNTS MEAN "TIMES I WAS ALERTED" — one row per alert actually sent, from
the `alerts` table. NOT the number of times price touched the wall: a level that
stays breached all day is one alert, not hundreds.

────────────────────────────────────────────────────────────────────────────────
OVERLAY DRAWER
────────────────────────────────────────────────────────────────────────────────

Three chart modes over one asset: Price+GEX, IV/RV, VoVol.

⚠ THE TOGGLE BAR AND THE LOOKBACK STRIP ARE BUILT **BEFORE** THE `try`, AND THE
`except` RETURNS BOTH.

Between them they carry eleven control ids — the toggle bar holds
`overlay-price/iv/vvol-btn` and the four RV pills, the strip the four Lookback
pills. If a failed build returned the error panel alone, those ids would leave
the layout entirely, `update_overlay_mode`, `update_rv_window_overlay` and
`update_tier_overlay` would point at components that do not exist, and — since
`suppress_callback_exceptions` is deliberately NOT set — there would be no way to
switch mode and recover short of a page reload. The panel goes BESIDE the bar, in
the graph's slot, never instead of it; the strip stays on top.

`legend_panel` is omitted from the error path deliberately: it is built inside the
`try` and may not exist when the handler runs.

⚠ THE RV BAR IS ALWAYS MOUNTED, hidden with `display: none` outside IV mode.
Swapping it for an empty `Div` removed the four pill ids from the layout and left
their callback aimed at nothing. The Lookback strip follows the same rule, hidden
in VoVol mode only — VoVol draws all four lookbacks at once and no markers.

⚠ THE LOOKBACK STRIP IS ONE THIN HORIZONTAL ROW ACROSS THE TOP OF THE DRAWER —
never a stack inside the right-hand column. That column is stacked from the
bottom, so every row added to it lifts the mode buttons by its height; four
stacked pills lifted them ~140 px. Above the chart the strip costs ~32 px of
chart height and lifts nothing.

⚠ THE CHART IS `responsive=True` — KEEP IT. With `responsive=False` the chart
never measured its space: from page load until the window was first resized it
drew at a fixed 700 × 450, so in a narrow drawer it ran over the right-hand
column and hid the legend panel and the mode buttons (seen 2026-11-26 in a
1,129-px window: a 370-px space, a 700-px chart, Price + GEX unclickable).
`responsive=True` sizes it to its space when it appears and whenever that space
changes.

⚠ VoVol IS PLOTTED x100. The stored value is `std(Δ log IV)` — a dimensionless
daily proportional change, so 0.186 means "IV typically moves 18.6% of its own
level per day". Plotted raw under a % label it reads 0.19%, off by 100 and
describing the wrong quantity. Only the rendering scales; the stored value stays
raw.

⚠ THE VoVol LOOP SHADOWS THE `tier` PARAMETER. `for tier, dash_style, opacity,
width in _vvol_tiers` rebinds it, leaving `tier == 252` after the branch. Harmless
today because nothing reads `tier` after that point — but anything added below it
that does would silently get 252 instead of the selected tier.
"""

import logging
import sqlite3
from datetime import datetime, timedelta

import pandas as pd
import plotly.graph_objects as go
from dash import html, dcc

from store import thesis_store
from store import alert_store
from config.asset_config import get_name_map
from market.strikes import format_strike
from market import iv_rules
from dashboard.theme import LEDGER, ALERT_DISPLAY, _error_panel
from dashboard.selectors import (
    _iv_alert, _pill, rv_pill_id, tier_pill_id, RV_PILLS, TIER_PILLS, DEFAULT_TIER,
)
from dashboard.reads import (
    get_gex_level_history, get_iv_history,
)

logger = logging.getLogger(__name__)


# ============================================================================
# HISTORY TAB HELPER FUNCTIONS
# ============================================================================

def history_load_from_db(underlying_symbol, expiry):
    """
    Load History-drawer data from theses / shifts / alerts.

    Returns (call_shifts, put_shifts, alerts, open_sides) where the shift and
    alert records are shaped exactly as the merge/format helpers below already
    expect — so swapping storage does not require rewriting them:
        shift -> {timestamp, old_strike, new_strike, direction, type}
        alert -> {timestamp, side, strike, action, price}
    `open_sides` is the set of sides with a live thesis, for the ACTIVE badge.
    """
    call_shifts, put_shifts, alerts, open_sides = [], [], [], set()
    try:
        for s in thesis_store.get_shifts_for(underlying_symbol, expiry):
            rec = {
                'timestamp': s['timestamp'],
                'old_strike': s['old_strike'],
                'new_strike': s['new_strike'],
                'direction': s['direction'],
                'type': s['shift_type'],
            }
            (call_shifts if s['side'] == 'call' else put_shifts).append(rec)
        # get_shifts_for is newest-first; the helpers expect oldest-first so
        # that [-1] is the most recent shift.
        call_shifts.reverse()
        put_shifts.reverse()

        for t in thesis_store.get_theses_for(underlying_symbol, expiry):
            if t['closed_at'] is None:
                open_sides.add(t['side'])

        for a in alert_store.get_alerts_for(underlying_symbol, expiry):
            alerts.append({
                'timestamp': a['timestamp'],
                'side': a['side'],
                'strike': a['strike'],
                'action': a['alert_type'],
                'price': a['price'],
            })
    except sqlite3.OperationalError as e:
        # Returns EMPTY, not the partially-accumulated lists. Falling through used
        # to hand back e.g. a full shift timeline with no alerts, which the drawer
        # renders as a complete history in which nothing ever alerted — plausible
        # and false. An empty result is the drawer's normal "no history" state.
        # open_sides is a SET (sides with a live thesis), not a list.
        logger.warning("history_load_from_db(%s, %s): database unavailable — %s",
                       underlying_symbol, expiry, e)
        return [], [], [], set()

    # NO broad `except` — same pattern as get_historical_snapshots_with_index_scores.
    # A defect propagates to build_history_section_content, which logs the traceback
    # and renders the error panel. The drawer can therefore only ever be complete,
    # genuinely empty, or visibly failed — never plausibly truncated.
    return call_shifts, put_shifts, alerts, open_sides


def history_calculate_trading_days(call_shift_events, put_shift_events, hit_history):
    """
    Calculate unique trading days from all events (Option 3: count unique dates)

    Args:
        call_shift_events: List of call shift event dicts
        put_shift_events: List of put shift event dicts
        hit_history: List of hit event dicts

    Returns:
        dict: {
            'call_trading_days': int,
            'put_trading_days': int,
            'total_trading_days': int
        }

    NO try/except. Set arithmetic over string slices cannot fail transiently;
    only a malformed event dict or a non-string timestamp reaches an exception.
    The old fallback returned zeros — and zero is a LEGITIMATE value the History
    drawer shows for an asset with no recorded activity, so a defect rendered as
    the specific claim "this asset has never been active". Propagates to
    build_history_section_content.
    """
    # Extract unique dates from call shift events
    call_shift_dates = set()
    for event in call_shift_events:
        if 'timestamp' in event:
            # Extract date portion (first 10 chars: YYYY-MM-DD)
            date_str = event['timestamp'][:10]
            call_shift_dates.add(date_str)

    # Extract unique dates from put shift events
    put_shift_dates = set()
    for event in put_shift_events:
        if 'timestamp' in event:
            date_str = event['timestamp'][:10]
            put_shift_dates.add(date_str)

    # Extract unique dates from call hits
    call_hit_dates = set()
    for hit in hit_history:
        if 'timestamp' in hit and hit.get('side') == 'call':
            date_str = hit['timestamp'][:10]
            call_hit_dates.add(date_str)

    # Extract unique dates from put hits
    put_hit_dates = set()
    for hit in hit_history:
        if 'timestamp' in hit and hit.get('side') == 'put':
            date_str = hit['timestamp'][:10]
            put_hit_dates.add(date_str)

    # Calculate per-side trading days (union of shifts and hits)
    call_trading_days = len(call_shift_dates | call_hit_dates)
    put_trading_days = len(put_shift_dates | put_hit_dates)

    # Total trading days (union of all activity)
    total_trading_days = len(call_shift_dates | call_hit_dates | put_shift_dates | put_hit_dates)

    return {
        'call_trading_days': call_trading_days,
        'put_trading_days': put_trading_days,
        'total_trading_days': total_trading_days
    }


def history_merge_events(call_shift_events, put_shift_events, hit_history, limit=None):
    """
    Merge shift events and hit events into single chronological timeline

    Args:
        call_shift_events: List of call shift event dicts
        put_shift_events: List of put shift event dicts
        hit_history: List of hit event dicts
        limit: Optional limit on number of events to return (None = all)

    Returns:
        list: Merged events sorted by timestamp (descending - newest first)

    NO try/except. Appending dicts, sorting on a string key and slicing cannot
    fail transiently; only a non-dict event or an uncomparable timestamp gets
    here. The old fallback `[]` is a LEGITIMATE value — an asset with no shifts
    and no alerts genuinely merges to an empty timeline — so a broken merge
    rendered as a clean, empty history. Propagates to build_history_section_content.
    """
    all_events = []

    # Add call shifts with type tag
    for event in call_shift_events:
        all_events.append({
            'type': 'shift',
            'side': 'call',
            'timestamp': event.get('timestamp', ''),
            'data': event
        })

    # Add put shifts with type tag
    for event in put_shift_events:
        all_events.append({
            'type': 'shift',
            'side': 'put',
            'timestamp': event.get('timestamp', ''),
            'data': event
        })

    # Add hits with type tag
    for hit in hit_history:
        all_events.append({
            'type': 'hit',
            'side': hit.get('side', ''),
            'timestamp': hit.get('timestamp', ''),
            'data': hit
        })

    # Sort by timestamp descending (newest first)
    all_events.sort(key=lambda x: x['timestamp'], reverse=True)

    # Apply limit if specified
    if limit is not None:
        all_events = all_events[:limit]

    return all_events


def history_merge_recent_events(call_shift_events, put_shift_events, hit_history):
    """
    Merge and return last 5 events

    Args:
        call_shift_events: List of call shift event dicts
        put_shift_events: List of put shift event dicts
        hit_history: List of hit event dicts

    Returns:
        list: Last 5 merged events
    """
    return history_merge_events(call_shift_events, put_shift_events, hit_history, limit=5)


def history_merge_all_events(call_shift_events, put_shift_events, hit_history):
    """
    Merge and return ALL events (for expanded view)

    Args:
        call_shift_events: List of call shift event dicts
        put_shift_events: List of put shift event dicts
        hit_history: List of hit event dicts

    Returns:
        list: All merged events
    """
    return history_merge_events(call_shift_events, put_shift_events, hit_history, limit=None)


def history_format_event_string(event):
    """
    Format a single event (shift or hit) as a display string

    Args:
        event: Dict with 'type', 'side', 'timestamp', 'data'

    Returns:
        str: Formatted event string

    NO outer try/except. dict.get calls and f-strings cannot fail transiently.
    The old fallback returned the literal string "Error formatting event", which
    was then RENDERED as a timeline row — visible, but a dead end: no traceback,
    no indication which event or which field. Propagating means one malformed
    event now fails the whole History drawer into an error panel rather than
    showing one bad line; a timeline with a corrupt row is not trustworthy for
    the rows around it either.

    The INNER bare `except:` below is deliberate and stays — it is a parse-or-slice
    fallback for a timestamp that is not ISO, not a broad catch.
    """
    event_type = event.get('type', '')
    side = event.get('side', '').upper()
    timestamp = event.get('timestamp', '')
    data = event.get('data', {})

    # Format timestamp as dd/mm HH:MM
    try:
        dt = datetime.fromisoformat(timestamp)
        time_str = dt.strftime('%d/%m %H:%M')
    except:
        time_str = timestamp[:16] if len(timestamp) >= 16 else timestamp

    if event_type == 'shift':
        # Format: "24/11 10:28 - CALL SHIFT: 7000→7200 HIGHER OUTSIDER"
        old_strike = data.get('old_strike', 0)
        new_strike = data.get('new_strike', 0)
        direction = data.get('direction', '')
        shift_type = data.get('type', '')
        return (f"{time_str} - {side} SHIFT: {format_strike(old_strike)}→"
                f"{format_strike(new_strike)} {direction} {shift_type}")

    elif event_type == 'hit':
        # "24/11 12:30 - PUT 7200 THESIS COMPLETED — FULLY (price:7185.00)"
        # A reversal invalidation has no wall and no price, so both are
        # optional here — formatting them blindly would raise on None.
        raw_action = data.get('action', '')
        action = ALERT_DISPLAY.get(raw_action, str(raw_action).upper())
        strike = data.get('strike')
        price = data.get('price')
        where = f" {format_strike(strike)}" if strike is not None else ""
        at = f" (price:{price:.2f})" if price is not None else ""
        return f"{time_str} - {side}{where} {action}{at}"

    else:
        return f"{time_str} - Unknown event type"


def _is_today(timestamp_str):
    """Check if a timestamp string is from today."""
    try:
        return datetime.fromisoformat(timestamp_str).date() == datetime.now().date()
    except:
        return False


def build_history_section_content(underlying_symbol_raw, expiry_raw):
    """
    Build history section content for a single asset+expiry.
    Reads JSON files on-demand and renders shift/hit history.
    """
    try:
        # Load asset name for display
        asset_mapping = get_name_map()
        asset_name = asset_mapping.get(underlying_symbol_raw, underlying_symbol_raw)

        # Load from theses / shifts / alerts for this asset+expiry
        (call_shift_events, put_shift_events,
         hit_history, open_sides) = history_load_from_db(underlying_symbol_raw, expiry_raw)

        # Compute stats
        trading_days = history_calculate_trading_days(call_shift_events, put_shift_events, hit_history)
        call_td = trading_days['call_trading_days']
        put_td = trading_days['put_trading_days']
        total_td = trading_days['total_trading_days']

        # "Times I was alerted" — one row per alert actually sent, not per touch.
        counts = alert_store.get_alert_counts(underlying_symbol_raw, expiry_raw)
        call_1st = counts.get(('call', '1st_highest'), 0)
        call_2nd = counts.get(('call', '2nd_highest'), 0)
        put_1st  = counts.get(('put', '1st_highest'), 0)
        put_2nd  = counts.get(('put', '2nd_highest'), 0)

        total_call_shifts = len(call_shift_events)
        total_put_shifts = len(put_shift_events)
        total_shifts = total_call_shifts + total_put_shifts

        avg_cs = round(total_call_shifts / call_td, 2) if call_td > 0 else 0
        avg_ps = round(total_put_shifts / put_td, 2) if put_td > 0 else 0
        avg_ch = round((call_1st + call_2nd) / call_td, 2) if call_td > 0 else 0
        avg_ph = round((put_1st + put_2nd) / put_td, 2) if put_td > 0 else 0

        # Last shifts
        last_call_shift = call_shift_events[-1] if call_shift_events else None
        last_put_shift = put_shift_events[-1] if put_shift_events else None

        def _fmt_shift(last_shift):
            if not last_shift:
                return "No shifts"
            try:
                dt = datetime.fromisoformat(last_shift.get('timestamp', ''))
                time_str = dt.strftime('%d/%m %H:%M')
                old_s = last_shift.get('old_strike', 0)
                new_s = last_shift.get('new_strike', 0)
                direction = last_shift.get('direction', '')
                stype = last_shift.get('type', '')
                return (f"{time_str} - {format_strike(old_s)}→{format_strike(new_s)} "
                        f"({direction}, {stype})")
            except:
                return "Error formatting shift"

        def _status_badge(side):
            # ACTIVE = a live (open) thesis exists on this side. A thesis that
            # completed or was invalidated is closed, so the side reads INACTIVE.
            if side in open_sides:
                label, color = 'ACTIVE', LEDGER['bull']
            else:
                label, color = 'INACTIVE', LEDGER['ink_500']
            return html.Span(label, style={
                'fontFamily': LEDGER['ff_ui'], 'fontSize': '9px', 'fontWeight': 'bold',
                'letterSpacing': '0.14em', 'color': color,
                'border': f"1px solid {color}", 'borderRadius': '2px',
                'padding': '1px 5px',
            })

        def _col_entry(label, value):
            return html.Div([
                html.Div(label, style={
                    'fontFamily': LEDGER['ff_ui'], 'fontSize': '9px',
                    'letterSpacing': '0.12em', 'color': LEDGER['ink_500'],
                    'marginBottom': '2px',
                }),
                html.Div(value, style={
                    'fontFamily': LEDGER['ff_mono'], 'fontSize': '11px',
                    'color': LEDGER['ink_800'],
                }),
            ], style={'marginBottom': '7px'})

        def _stat_tile(label, value):
            return html.Div([
                html.Div(value, style={
                    'fontFamily': LEDGER['ff_mono'], 'fontSize': '14px',
                    'color': LEDGER['ink_900'], 'fontWeight': 'bold',
                }),
                html.Div(label, style={
                    'fontFamily': LEDGER['ff_ui'], 'fontSize': '9px',
                    'color': LEDGER['ink_500'], 'letterSpacing': '0.1em',
                    'marginTop': '2px',
                }),
            ], style={
                'flex': '1 1 60px', 'textAlign': 'center', 'padding': '6px 4px',
                'backgroundColor': LEDGER['ink_050'],
                'border': f"1px solid {LEDGER['ink_200']}",
                'borderRadius': '3px',
            })

        def _hairline_label(text):
            return html.Div([
                html.Div(style={'flex': '1', 'height': '1px',
                                'backgroundColor': LEDGER['ink_200']}),
                html.Span(text, style={
                    'fontFamily': LEDGER['ff_ui'], 'fontSize': '9px',
                    'letterSpacing': '0.2em', 'color': LEDGER['ink_500'],
                    'margin': '0 8px',
                }),
                html.Div(style={'flex': '1', 'height': '1px',
                                'backgroundColor': LEDGER['ink_200']}),
            ], style={'display': 'flex', 'alignItems': 'center',
                      'marginBottom': '10px'})

        # Merge events
        recent_events = history_merge_recent_events(call_shift_events, put_shift_events, hit_history)
        all_events = history_merge_all_events(call_shift_events, put_shift_events, hit_history)

        # Styles for today highlighting + per-type color coding.
        # Shift = violet (institutional repositioning); Hit = amber (price at the wall).
        # Today events: bigger + underlined. No special color for "today" alone.
        _shift_color = LEDGER['violet']
        _hit_color = LEDGER['amber']

        def _ev_style(ev, sm=False):
            base_size = '11px' if sm else '12px'
            today_size = '13px' if sm else '14px'
            color = _shift_color if ev.get('type') == 'shift' else _hit_color
            is_today = _is_today(ev.get('timestamp', ''))
            mb = '2px' if sm else '3px'
            style = {'fontSize': today_size if is_today else base_size,
                     'marginBottom': mb, 'color': color}
            if is_today:
                style['fontWeight'] = 'bold'
                style['textDecoration'] = 'underline'
            return style

        recent_items = [
            html.Li(history_format_event_string(ev), style=_ev_style(ev))
            for ev in recent_events
        ] or [html.Li("No recent events", style={'fontSize': '12px', 'fontStyle': 'italic'})]

        all_items = [
            html.Li(history_format_event_string(ev), style=_ev_style(ev, sm=True))
            for ev in all_events
        ] or [html.Li("No events", style={'fontSize': '11px', 'fontStyle': 'italic'})]

        # Format expiry for display
        try:
            expiry_display = pd.to_datetime(expiry_raw).strftime('%d/%m/%y')
        except:
            expiry_display = expiry_raw

        return html.Div([

            # Header: asset name + expiry
            html.Div([
                html.Span(asset_name, style={
                    'fontFamily': LEDGER['ff_display'], 'fontStyle': 'italic',
                    'fontSize': '20px', 'color': LEDGER['ink_900'],
                }),
                html.Span(expiry_display, style={
                    'fontFamily': LEDGER['ff_mono'], 'fontSize': '11px',
                    'color': LEDGER['ink_500'], 'alignSelf': 'flex-end',
                    'paddingBottom': '2px',
                }),
            ], style={
                'display': 'flex', 'alignItems': 'baseline', 'gap': '10px',
                'marginBottom': '12px', 'paddingBottom': '10px',
                'borderBottom': f"1px solid {LEDGER['ink_200']}",
            }),

            # Call / Put two-column block
            html.Div([
                html.Div([
                    html.Div("CALL", style={
                        'fontFamily': LEDGER['ff_ui'], 'fontSize': '9px',
                        'fontWeight': 'bold', 'letterSpacing': '0.2em',
                        'color': LEDGER['ink_500'], 'marginBottom': '8px',
                    }),
                    html.Div(_status_badge('call'),
                             style={'marginBottom': '8px'}),
                    _col_entry('LAST SHIFT', _fmt_shift(last_call_shift)),
                    _col_entry('HITS',
                               f"{call_1st + call_2nd}  ·  1st {call_1st}  ·  2nd {call_2nd}"),
                ], style={
                    'flex': '1', 'paddingRight': '14px',
                    'borderRight': f"1px solid {LEDGER['ink_200']}",
                }),
                html.Div([
                    html.Div("PUT", style={
                        'fontFamily': LEDGER['ff_ui'], 'fontSize': '9px',
                        'fontWeight': 'bold', 'letterSpacing': '0.2em',
                        'color': LEDGER['ink_500'], 'marginBottom': '8px',
                    }),
                    html.Div(_status_badge('put'),
                             style={'marginBottom': '8px'}),
                    _col_entry('LAST SHIFT', _fmt_shift(last_put_shift)),
                    _col_entry('HITS',
                               f"{put_1st + put_2nd}  ·  1st {put_1st}  ·  2nd {put_2nd}"),
                ], style={
                    'flex': '1', 'paddingLeft': '14px',
                }),
            ], style={'display': 'flex', 'marginBottom': '14px'}),

            # Stats
            _hairline_label('STATS'),
            html.Div([
                _stat_tile('SHIFTS', str(total_shifts)),
                _stat_tile('CALL', f"{total_call_shifts} · {avg_cs}/d"),
                _stat_tile('PUT', f"{total_put_shifts} · {avg_ps}/d"),
                _stat_tile('DAYS', str(total_td)),
                _stat_tile('CALL HITS', f"{avg_ch}/d"),
                _stat_tile('PUT HITS', f"{avg_ph}/d"),
            ], style={
                'display': 'flex', 'gap': '4px', 'flexWrap': 'wrap',
                'marginBottom': '14px',
            }),

            # Recent Events (last 5)
            _hairline_label('RECENT EVENTS'),
            html.Ul(recent_items, style={
                'marginTop': '0', 'marginBottom': '14px',
                'paddingLeft': '20px',
                'fontFamily': LEDGER['ff_mono'],
            }),

            # Complete Event Timeline — collapsible, scroll-limited
            html.Details([
                html.Summary(
                    f"Complete Event Timeline  ({len(all_events)} events)",
                    style={
                        'fontFamily': LEDGER['ff_ui'], 'fontSize': '10px',
                        'letterSpacing': '0.14em', 'color': LEDGER['ink_700'],
                        'fontWeight': 'bold', 'cursor': 'pointer',
                        'marginBottom': '6px', 'userSelect': 'none',
                    },
                ),
                html.Ul(all_items, style={
                    'marginTop': '8px', 'paddingLeft': '20px',
                    'maxHeight': '280px', 'overflowY': 'auto',
                    'backgroundColor': LEDGER['ink_050'],
                    'padding': '12px', 'borderRadius': '3px',
                    'border': f"1px solid {LEDGER['ink_200']}",
                    'fontFamily': LEDGER['ff_mono'],
                }),
            ]),

        ])

    except Exception as e:
        # logger.exception IS print + traceback.print_exc(), done properly: same
        # stack, but timestamped, levelled, and written to the log file too. The
        # function-local `import traceback` existed only because there was no logger.
        logger.exception("build_history_section_content: failed to build the History drawer")
        return _error_panel("History drawer", e)


# ============================================================================
# OVERLAY DRAWER
# ============================================================================

def _parse_signal_ts(t: str):
    """Parse a timestamp string from any signal DB.
    engine.py stores as datetime.now().isoformat() → 'YYYY-MM-DDTHH:MM:SS.ffffff'.
    Normalise to space-separator so fromisoformat handles both with and without microseconds.
    """
    return datetime.fromisoformat(t.replace('T', ' '))


def build_combined_overlay(underlying_symbol, expiry, mode='price',
                           rv_window=iv_rules.SPREAD_RV_WINDOW,
                           tier=DEFAULT_TIER):
    """Combined overlay: spot price + static GEX levels (Price mode) or IV/RV volatility (IV mode).
    Toggle via mode='price'|'iv'. Price sourced from gex_signals; x-axis uses market-hours rangebreaks.
    """
    # Toggle bar — built BEFORE the try so the except can return it too.
    #
    # These are pure functions of `mode`, `rv_window` and `tier` (all parameters)
    # and module-level LEDGER; nothing here reads anything computed inside the
    # try, so building it earlier produces identical components.
    #
    # The error path MUST return this bar AND the Lookback strip below. The bar
    # carries overlay-price/iv/vvol-btn and the four RV pill ids, the strip the
    # four Lookback pill ids; dropping them from the layout leaves
    # update_overlay_mode, update_rv_window_overlay and update_tier_overlay
    # pointing at components that do not exist, and suppress_callback_exceptions
    # is deliberately not set.
    def _toggle_btn(label, btn_id, active):
        return html.Div(label, id=btn_id, n_clicks=0, style={
            'padding': '6px 14px',
            'fontFamily': LEDGER['ff_ui'],
            'fontSize': '11px',
            'letterSpacing': '0.12em',
            'textTransform': 'uppercase',
            'cursor': 'pointer',
            'fontWeight': 700 if active else 400,
            'color': LEDGER['ink_900'] if active else LEDGER['ink_500'],
            'backgroundColor': LEDGER['ink_200'] if active else 'transparent',
            'border': f"1px solid {LEDGER['ink_300']}",
            'borderRadius': '3px',
            'textAlign': 'center',
            'userSelect': 'none',
        })

    _rv_win_btn = _pill     # the shared pill; this bar differed only in padding

    rv_win_bar = html.Div([
        html.Div("RV Window", style={
            'fontSize': '9px', 'color': LEDGER['ink_400'], 'letterSpacing': '0.10em',
            'textTransform': 'uppercase', 'fontFamily': LEDGER['ff_ui'],
            'marginBottom': '4px', 'textAlign': 'center',
        }),
        *[_rv_win_btn(f'{w}d', rv_pill_id('overlay', w), rv_window == w)
          for w in RV_PILLS],
    ], style={
        # Always mounted, hidden outside IV mode. Swapping this for an empty
        # Div removed the four pill ids from the layout entirely, leaving
        # update_rv_window_overlay pointing at components that did not exist
        # (suppress_callback_exceptions is deliberately not set).
        'display': 'flex' if mode == 'iv' else 'none',
        'flexDirection': 'column', 'gap': '4px',
        'padding': '8px 8px 4px 8px',
        'borderTop': f"1px solid {LEDGER['ink_200']}",
        'marginTop': '4px',
    })

    # The Lookback strip — how much history the OVERPRICED / UNDERPRICED markers
    # are judged against: the last 22, 90, 180 or 252 daily IV readings. ONE thin
    # row across the TOP of the drawer, above the chart and its right-hand column
    # — never a stack inside that column, which lifts the mode buttons by its
    # height (see the module docstring). Shown in
    # Price + GEX and IV / RV, the two modes that draw those markers; hidden in
    # VoVol, which draws all four lookbacks at once and no markers. Same rules as
    # the RV bar above: the shared pill, ALWAYS MOUNTED (hidden, never removed) so
    # update_tier_overlay always has its four inputs, and — being inside rebuilt
    # content — that callback carries the triggered-value guard.
    show_tier_strip = mode in ('price', 'iv')
    strip_px, strip_gap_px = 26, 6
    tier_bar = html.Div([
        html.Div("Lookback", style={
            'fontSize': '9px', 'color': LEDGER['ink_400'], 'letterSpacing': '0.10em',
            'textTransform': 'uppercase', 'fontFamily': LEDGER['ff_ui'],
            'marginRight': '4px',
        }),
        *[_pill(f'{t}d', tier_pill_id('overlay', t), tier == t)
          for t in TIER_PILLS],
    ], style={
        'display': 'flex' if show_tier_strip else 'none',
        'flexDirection': 'row', 'alignItems': 'center',
        'justifyContent': 'flex-end', 'gap': '6px',
        'height': f'{strip_px}px', 'marginBottom': f'{strip_gap_px}px',
    })
    # The chart row gives up the strip's height while it shows, and has it back
    # in VoVol, where the strip is hidden — the drawer's total height is unchanged.
    row_height = (f'calc(max(56vh, 590px) - 32px - {strip_px + strip_gap_px}px)'
                  if show_tier_strip else 'calc(max(56vh, 590px) - 32px)')

    toggle_bar = html.Div([
        _toggle_btn('Price + GEX', 'overlay-price-btn', mode == 'price'),
        _toggle_btn('IV / RV',     'overlay-iv-btn',    mode == 'iv'),
        _toggle_btn('VoVol',       'overlay-vvol-btn',  mode == 'vvol'),
        rv_win_bar,
    ], style={
        'display': 'flex',
        'flexDirection': 'column',
        'gap': '6px',
        'padding': '10px 8px',
    })

    try:
        from bisect import bisect_left

        gex_level_history = get_gex_level_history(underlying_symbol)
        iv_data = get_iv_history(underlying_symbol, expiry)

        # Split GEX history into per-metric lists
        r1_rows = [r for r in gex_level_history if r['metric_type'] == 'abs_gamma']
        cw_rows = [r for r in gex_level_history if r['metric_type'] == 'call_wall']
        pw_rows = [r for r in gex_level_history if r['metric_type'] == 'put_wall']
        zg_rows = [r for r in gex_level_history if r['metric_type'] == 'zero_gamma']

        if not r1_rows:
            return html.Div("No intraday price data available",
                            style={'color': LEDGER['ink_500'], 'fontStyle': 'italic', 'padding': '20px'})

        # Spot price time-series from R1 rows (used in price mode; also drives legend panel)
        timestamps  = [r['timestamp']    for r in r1_rows]
        spot_prices = [r['spot_price']   for r in r1_rows]
        distances   = [r['distance_pct'] for r in r1_rows]

        # --- shared helpers ---
        def _last_valid(rows):
            for r in reversed(rows):
                if r.get('strike_price') is not None:
                    return r
            return None

        def _fmt_dur(hours):
            if hours < 1:
                return f"{max(1, int(hours * 60))}m"
            if hours < 24:
                return f"{hours:.1f}h"
            return f"{hours / 24:.1f}d"

        def _stickiness_hours(rows):
            if not rows:
                return None
            current = rows[-1].get('strike_price')
            if current is None:
                return None
            stable_since = rows[-1]['timestamp']
            for r in reversed(rows):
                if r.get('strike_price') == current:
                    stable_since = r['timestamp']
                else:
                    break
            try:
                return (datetime.now() - _parse_signal_ts(stable_since)).total_seconds() / 3600
            except Exception:
                return None

        def _drift_today(rows):
            today = datetime.now().date().isoformat()
            tr = [r for r in rows if r.get('timestamp', '').startswith(today)
                  and r.get('strike_price') is not None]
            if not tr:
                return 0, None, None
            shifts, prev = 0, tr[0]['strike_price']
            for r in tr[1:]:
                if r['strike_price'] != prev:
                    shifts += 1
                    prev = r['strike_price']
            return shifts, tr[0]['strike_price'], tr[-1]['strike_price']

        def _regime_info(rows):
            if not rows:
                return None, None
            current = rows[-1].get('regime')
            if not current:
                return None, None
            since = rows[-1]['timestamp']
            for r in reversed(rows):
                if r.get('regime') == current:
                    since = r['timestamp']
                else:
                    break
            try:
                hours = (datetime.now() - _parse_signal_ts(since)).total_seconds() / 3600
                return current, hours
            except Exception:
                return current, None

        # Build legend_entries (current value + annotation per metric) — used by both modes
        legend_entries = []
        for tag, color, rows in [
            ('R1', LEDGER['amber'],  r1_rows),
            ('CW', LEDGER['bear'],   cw_rows),
            ('PW', LEDGER['bull'],   pw_rows),
            ('ZG', LEDGER['violet'], zg_rows),
        ]:
            last = _last_valid(rows)
            if not last:
                continue
            if tag == 'ZG':
                regime, reg_h = _regime_info(rows)
                if regime and reg_h is not None:
                    annotation = f"{regime} · {_fmt_dur(reg_h)}"
                elif regime:
                    annotation = regime
                else:
                    annotation = None
            else:
                stick_h = _stickiness_hours(rows)
                shifts, first_s, last_s = _drift_today(rows)
                if shifts == 0:
                    annotation = f"stable {_fmt_dur(stick_h)}" if stick_h is not None else None
                else:
                    parts = []
                    if stick_h is not None:
                        parts.append(f"{_fmt_dur(stick_h)}")
                    parts.append(f"{shifts}× today")
                    annotation = " · ".join(parts)
            legend_entries.append({
                'y': last['strike_price'], 'tag': tag,
                'color': color, 'annotation': annotation,
            })

        rank1_strike = r1_rows[-1]['strike_price'] if r1_rows else None

        # IV alert marker buckets — populated by whichever mode is active
        buckets = {}

        # --- MODE-SPLIT FIGURE BUILDING ---
        fig = go.Figure()

        if mode == 'price':
            # Spot price line
            fig.add_trace(go.Scatter(
                x=timestamps, y=spot_prices, mode='lines+markers',
                name='Spot', showlegend=False,
                line=dict(color=LEDGER['amber'], width=2.2),
                marker=dict(color=LEDGER['amber'], size=5),
                customdata=distances,
                hovertemplate='%{y:.2f}<br>Distance: %{customdata:.2f}%<extra></extra>'
            ))

            # Static horizontal GEX level lines (replacing stepped time-series)
            for tag, color, rows in [
                ('R1', LEDGER['amber'],  r1_rows),
                ('CW', LEDGER['bear'],   cw_rows),
                ('PW', LEDGER['bull'],   pw_rows),
                ('ZG', LEDGER['violet'], zg_rows),
            ]:
                last = _last_valid(rows)
                if not last or last.get('strike_price') is None:
                    continue
                strike = last['strike_price']
                fig.add_shape(
                    type='line', xref='paper', x0=0, x1=1,
                    yref='y', y0=strike, y1=strike,
                    line=dict(color=color, width=1.0, dash='dot')
                )

            # Pinning zone — shaded band around current R1
            if rank1_strike is not None:
                fig.add_shape(
                    type='rect', xref='paper', x0=0, x1=1,
                    yref='y', y0=rank1_strike * 0.998, y1=rank1_strike * 1.002,
                    fillcolor=LEDGER['amber_hot'], opacity=0.15,
                    line=dict(width=0), layer='below',
                )
                legend_entries.append({
                    'y': rank1_strike, 'tag': 'Pin Zone ±0.2%', 'color': LEDGER['amber_hot'],
                })

            # IV alert markers — plotted at spot price y-position (bisect to nearest tick)
            if iv_data and r1_rows:
                gex_ts_parsed = [_parse_signal_ts(t) for t in timestamps]
                buckets = {
                    'OVERPRICED':  {'ts': [], 'prices': [], 'sides': []},
                    'UNDERPRICED': {'ts': [], 'prices': [], 'sides': []},
                }
                for d in iv_data:
                    # Derived from the stored per-tier z, not read from a column.
                    if not any(_iv_alert(d, s, tier)[0] for s in ('call', 'put')):
                        continue
                    try:
                        alert_ts = _parse_signal_ts(d['timestamp'])
                    except ValueError:
                        continue
                    idx = bisect_left(gex_ts_parsed, alert_ts)
                    if idx >= len(gex_ts_parsed):
                        idx = len(gex_ts_parsed) - 1
                    elif idx > 0:
                        if abs((gex_ts_parsed[idx - 1] - alert_ts).total_seconds()) < abs((gex_ts_parsed[idx] - alert_ts).total_seconds()):
                            idx -= 1
                    price_at_alert = spot_prices[idx]
                    for side, key in [('CE', 'call'), ('PE', 'put')]:
                        alert_val, _ = _iv_alert(d, key, tier)
                        if alert_val is None:
                            continue
                        b = buckets[alert_val]
                        b['ts'].append(d['timestamp'])
                        b['prices'].append(price_at_alert)
                        b['sides'].append(side)

                marker_style = {
                    'OVERPRICED':  {'color': LEDGER['bear'], 'symbol': 'triangle-down', 'name': 'OVERPRICED'},
                    'UNDERPRICED': {'color': LEDGER['bull'], 'symbol': 'triangle-up',   'name': 'UNDERPRICED'},
                }
                for label, b in buckets.items():
                    if not b['ts']:
                        continue
                    s = marker_style[label]
                    fig.add_trace(go.Scatter(
                        x=b['ts'], y=b['prices'], mode='markers', yaxis='y',
                        name=s['name'], showlegend=False,
                        marker=dict(color=s['color'], size=10, symbol=s['symbol']),
                        text=b['sides'],
                        hovertemplate=f"%{{text}} {label}<br>%{{y:.2f}}<extra></extra>"
                    ))

            # Y-axis: spot ±2.5% action band; far-out GEX levels clip off-chart (flagged in panel)
            yaxis_config = dict(title=None, automargin=True)
            y_min_padded = y_max_padded = None
            if spot_prices:
                current_spot = spot_prices[-1]
                band_lo = current_spot * 0.975
                band_hi = current_spot * 1.025
                range_values = [band_lo, band_hi]
                range_values.extend(e['y'] for e in legend_entries if band_lo <= e['y'] <= band_hi)
                if rank1_strike is not None and band_lo <= rank1_strike <= band_hi:
                    range_values.extend([rank1_strike * 1.002, rank1_strike * 0.998])
                if range_values:
                    y_min, y_max = min(range_values), max(range_values)
                    y_pad = (y_max - y_min) * 0.05 if y_max > y_min else y_min * 0.01
                    y_min_padded = y_min - y_pad
                    y_max_padded = y_max + y_pad
                    yaxis_config['range'] = [y_min_padded, y_max_padded]
                    yaxis_config['autorange'] = False

        elif mode == 'iv':
            # Call IV, Put IV, RV on a single clean y-axis
            if iv_data:
                iv_timestamps = [d['timestamp'] for d in iv_data]
                call_ivs = [d['call_iv'] for d in iv_data]
                put_ivs  = [d['put_iv']  for d in iv_data]
                rv_col = f'rv_{rv_window}'
                rvs    = [d.get(rv_col) for d in iv_data]
                rv_label = f'RV ({rv_window}d)'

                fig.add_trace(go.Scatter(
                    x=iv_timestamps, y=call_ivs, mode='lines+markers',
                    name='Call IV', showlegend=False,
                    line=dict(color=LEDGER['violet'], width=1.5, dash='dash'),
                    marker=dict(color=LEDGER['violet'], size=4),
                    hovertemplate='CE IV: %{y:.1f}%<extra></extra>'
                ))
                fig.add_trace(go.Scatter(
                    x=iv_timestamps, y=put_ivs, mode='lines+markers',
                    name='Put IV', showlegend=False,
                    line=dict(color=LEDGER['teal'], width=1.5, dash='dash'),
                    marker=dict(color=LEDGER['teal'], size=4),
                    hovertemplate='PE IV: %{y:.1f}%<extra></extra>'
                ))
                fig.add_trace(go.Scatter(
                    x=iv_timestamps, y=rvs, mode='lines+markers',
                    name=rv_label, showlegend=False,
                    line=dict(color=LEDGER['ink_500'], width=1.3, dash='dot'),
                    marker=dict(color=LEDGER['ink_500'], size=4),
                    hovertemplate=f'{rv_label}: %{{y:.1f}}%<extra></extra>'
                ))

                # IV alert markers at actual IV values (no spot-price lookup needed)
                buckets = {
                    'OVERPRICED':  {'ts': [], 'prices': [], 'sides': []},
                    'UNDERPRICED': {'ts': [], 'prices': [], 'sides': []},
                }
                for d in iv_data:
                    if not any(_iv_alert(d, s, tier)[0] for s in ('call', 'put')):
                        continue
                    for side, key, iv_key in [
                        ('CE', 'call', 'call_iv'),
                        ('PE', 'put',  'put_iv'),
                    ]:
                        alert_val, _ = _iv_alert(d, key, tier)
                        iv_val = d.get(iv_key)
                        if alert_val is None or iv_val is None:
                            continue
                        b = buckets[alert_val]
                        b['ts'].append(d['timestamp'])
                        b['prices'].append(iv_val)
                        b['sides'].append(side)

                marker_style = {
                    'OVERPRICED':  {'color': LEDGER['bear'], 'symbol': 'triangle-down', 'name': 'OVERPRICED'},
                    'UNDERPRICED': {'color': LEDGER['bull'], 'symbol': 'triangle-up',   'name': 'UNDERPRICED'},
                }
                for label, b in buckets.items():
                    if not b['ts']:
                        continue
                    s = marker_style[label]
                    fig.add_trace(go.Scatter(
                        x=b['ts'], y=b['prices'], mode='markers',
                        name=s['name'], showlegend=False,
                        marker=dict(color=s['color'], size=10, symbol=s['symbol']),
                        text=b['sides'],
                        hovertemplate=f"%{{text}} {label}<br>%{{y:.1f}}%<extra></extra>"
                    ))

            yaxis_config = dict(title='Volatility %', autorange=True, automargin=True)
            y_min_padded = y_max_padded = None

        else:  # mode == 'vvol'
            if iv_data:
                _vvol_tiers = [
                    (22,  'solid', 1.0, 1.5),
                    (90,  'solid', 0.7, 1.3),
                    (180, 'dash',  0.8, 1.2),
                    (252, 'dot',   0.7, 1.2),
                ]
                for tier, dash_style, opacity, width in _vvol_tiers:
                    ce_col = f'call_vvol_{tier}'
                    pe_col = f'put_vvol_{tier}'
                    ce_ts = [r['timestamp'] for r in iv_data if r.get(ce_col) is not None]
                    pe_ts = [r['timestamp'] for r in iv_data if r.get(pe_col) is not None]
                    # ⚠ x100 FOR DISPLAY. VoVol is std(delta log IV) — a
                    # dimensionless daily proportional change, so 0.186 means
                    # "IV typically moves 18.6% of its own level per day".
                    # Plotted raw under a % label it would read 0.19%, off by
                    # 100 and describing the wrong quantity. The stored value
                    # stays raw; only the rendering scales.
                    ce_vals = [r[ce_col] * 100 for r in iv_data if r.get(ce_col) is not None]
                    pe_vals = [r[pe_col] * 100 for r in iv_data if r.get(pe_col) is not None]
                    if ce_vals:
                        fig.add_trace(go.Scatter(
                            x=ce_ts, y=ce_vals, mode='lines+markers',
                            name=f'CE VoVol {tier}d', showlegend=False,
                            line=dict(color=LEDGER['violet'], width=width, dash=dash_style),
                            marker=dict(color=LEDGER['violet'], size=3, opacity=opacity),
                            opacity=opacity,
                            hovertemplate=f'CE VoVol {tier}d: %{{y:.2f}}%<extra></extra>'
                        ))
                    if pe_vals:
                        fig.add_trace(go.Scatter(
                            x=pe_ts, y=pe_vals, mode='lines+markers',
                            name=f'PE VoVol {tier}d', showlegend=False,
                            line=dict(color=LEDGER['teal'], width=width, dash=dash_style),
                            marker=dict(color=LEDGER['teal'], size=3, opacity=opacity),
                            opacity=opacity,
                            hovertemplate=f'PE VoVol {tier}d: %{{y:.2f}}%<extra></extra>'
                        ))

            # Not "Vol of Vol (%)" any more: the quantity is a PROPORTIONAL daily
            # change in IV, not a spread in vol points, and the label has to say
            # which — "3%" meant something different before the log form.
            yaxis_config = dict(title='Vol of Vol (% of IV / day)',
                                autorange=True, automargin=True)
            y_min_padded = y_max_padded = None

        # Shared x-axis config (identical for all modes)
        now = datetime.now()
        _td, _tdays = now.date(), []
        while len(_tdays) < 2:
            if _td.weekday() < 5:
                _tdays.append(_td)
            _td -= timedelta(days=1)
        x_start = datetime(_tdays[-1].year, _tdays[-1].month, _tdays[-1].day, 9, 15).strftime('%Y-%m-%d %H:%M:%S')
        x_end = (now + timedelta(minutes=30)).strftime('%Y-%m-%d %H:%M:%S')

        fig.update_layout(
            xaxis=dict(
                type='date',
                title=None,
                range=[x_start, x_end],
                rangebreaks=[
                    dict(bounds=['sat', 'mon']),
                    dict(bounds=[15.5, 9.25], pattern='hour'),
                ],
                tickmode='auto',
                nticks=8,
                tickformat='%H:%M<br>%d %b',
                tickangle=0,
                showticklabels=True,
                automargin=True,
            ),
            yaxis=yaxis_config,
            autosize=True,
            margin=dict(t=10, b=40, l=0, r=10),
            showlegend=False,
            uirevision=f"{underlying_symbol}_{mode}",
            hovermode='x unified',
            dragmode='pan'
        )

        # Legend panel — unchanged; off-chart entries flagged ↑/↓
        legend_entries.sort(key=lambda e: e['y'], reverse=True)
        legend_children = []
        for e in legend_entries:
            off = None
            if y_min_padded is not None:
                if e['y'] > y_max_padded:
                    off = '↑'
                elif e['y'] < y_min_padded:
                    off = '↓'
            value_text = format_strike(e['y'], grouped=True)
            if off:
                value_text = f"{value_text} {off}"
            annotation = e.get('annotation')
            row_opacity = 0.55 if off else 1.0
            main_row = html.Div([
                html.Span(e['tag'], style={
                    'color': e['color'], 'fontFamily': LEDGER['ff_mono'],
                    'fontSize': '13px', 'fontWeight': '600', 'opacity': row_opacity,
                }),
                html.Span(value_text, style={
                    'color': e['color'], 'fontFamily': LEDGER['ff_mono'],
                    'fontSize': '13px', 'opacity': row_opacity,
                }),
            ], style={'display': 'flex', 'justifyContent': 'space-between', 'alignItems': 'baseline'})
            children = [main_row]
            if annotation:
                children.append(html.Div(annotation, style={
                    'color': e['color'], 'fontFamily': LEDGER['ff_mono'],
                    'fontSize': '11px', 'opacity': row_opacity, 'paddingTop': '2px',
                }))
            legend_children.append(html.Div(children, style={
                'padding': '8px 12px',
                'borderBottom': f"1px solid {LEDGER['ink_200']}",
            }))

        def _panel_row(tag, value_text, color):
            return html.Div(html.Div([
                html.Span(tag, style={
                    'color': color, 'fontFamily': LEDGER['ff_mono'],
                    'fontSize': '13px', 'fontWeight': '600',
                }),
                html.Span(value_text, style={
                    'color': color, 'fontFamily': LEDGER['ff_mono'],
                    'fontSize': '13px',
                }),
            ], style={'display': 'flex', 'justifyContent': 'space-between', 'alignItems': 'baseline'}),
            style={'padding': '8px 12px', 'borderBottom': f"1px solid {LEDGER['ink_200']}"})

        vol_children = []
        if spot_prices:
            vol_children.append(_panel_row('Spot', f"{spot_prices[-1]:,.2f}", LEDGER['amber']))
        if iv_data:
            _lc = next((d['call_iv'] for d in reversed(iv_data) if d.get('call_iv') is not None), None)
            _lp = next((d['put_iv']  for d in reversed(iv_data) if d.get('put_iv')  is not None), None)
            for tag, val, color in [
                ('CE IV', _lc, LEDGER['violet']),
                ('PE IV', _lp, LEDGER['teal']),
            ]:
                if val is not None:
                    vol_children.append(_panel_row(tag, f"{val:.1f}%", color))
            for _tier in RV_PILLS:
                _rv_val = next((d[f'rv_{_tier}'] for d in reversed(iv_data)
                                if d.get(f'rv_{_tier}') is not None), None)
                if _rv_val is not None:
                    vol_children.append(_panel_row(f'RV {_tier}d', f"{_rv_val:.1f}%", LEDGER['ink_500']))

        _alert_defs = [
            ('OVERPRICED',  '▼', LEDGER['bear'], 'Overpriced'),
            ('UNDERPRICED', '▲', LEDGER['bull'], 'Underpriced'),
        ]
        alert_children = []
        for key, sym, color, label in _alert_defs:
            if buckets.get(key) and buckets[key]['ts']:
                alert_children.append(html.Div(
                    html.Span(f"{sym}  {label}", style={
                        'color': color, 'fontFamily': LEDGER['ff_mono'], 'fontSize': '12px',
                    }),
                    style={'padding': '6px 12px', 'borderBottom': f"1px solid {LEDGER['ink_200']}"},
                ))

        def _section_header(title):
            return html.Div(title, style={
                'color': LEDGER['ink_500'], 'fontFamily': LEDGER['ff_ui'],
                'fontSize': '11px', 'letterSpacing': '0.08em',
                'textTransform': 'uppercase', 'padding': '10px 12px',
                'borderBottom': f"1px solid {LEDGER['ink_200']}",
            })

        panel_contents = []
        if legend_children:
            panel_contents += [_section_header('GEX Levels'), *legend_children]
        if vol_children:
            panel_contents += [_section_header('Spot & Vol'), *vol_children]
        if alert_children:
            panel_contents += [_section_header('IV Alerts'), *alert_children]

        legend_panel = html.Div(
            panel_contents if panel_contents else [],
            style={
                'flex': '1',
                'overflowY': 'auto',
                'backgroundColor': LEDGER['ink_050'],
                'border': f"1px solid {LEDGER['ink_200']}",
                'borderRadius': '4px',
            },
        )

        # toggle_bar / rv_win_bar / tier_bar are built above the try — see the
        # note there.
        right_col = html.Div(
            [legend_panel, toggle_bar],
            style={
                'flex': '0 0 190px',
                'flexShrink': '1',
                'marginLeft': '12px',
                'display': 'flex',
                'flexDirection': 'column',
                'height': '100%',
                'gap': '0',
            },
        )

        # responsive=True: the chart sizes itself to its space — see the module
        # docstring for what responsive=False did.
        return html.Div([
            tier_bar,
            html.Div(
                [
                    html.Div(
                        dcc.Graph(figure=fig, config={'displayModeBar': True, 'scrollZoom': True},
                                  responsive=True, style={'height': '100%'}),
                        style={'flex': '1 1 auto', 'minWidth': '0', 'height': '100%'},
                    ),
                    right_col,
                ],
                style={
                    'display': 'flex', 'alignItems': 'stretch', 'width': '100%',
                    'height': row_height,
                },
            ),
        ])

    except Exception as e:
        logger.exception("build_combined_overlay(%s, %s, mode=%s): failed to build the drawer",
                         underlying_symbol, expiry, mode)
        # Mirrors the success layout: the Lookback strip on top, the panel in the
        # graph's slot, toggle_bar in the 190px right column. All eleven control ids
        # stay mounted, so the mode, RV and Lookback callbacks still have components
        # to fire from and you can switch mode to recover rather than reloading.
        # legend_panel is omitted deliberately — it is built inside the try and
        # may not exist when this runs.
        return html.Div([
            tier_bar,
            html.Div(
                [
                    html.Div(
                        _error_panel("Overlay drawer", e),
                        style={'flex': '1 1 auto', 'minWidth': '0', 'padding': '12px'},
                    ),
                    html.Div(
                        [toggle_bar],
                        style={
                            'flex': '0 0 190px',
                            'flexShrink': '1',
                            'marginLeft': '12px',
                            'display': 'flex',
                            'flexDirection': 'column',
                            'height': '100%',
                            'gap': '0',
                        },
                    ),
                ],
                style={
                    'display': 'flex', 'alignItems': 'stretch', 'width': '100%',
                    'height': row_height,
                },
            ),
        ])
