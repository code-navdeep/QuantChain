"""
callbacks — all 19 of them, plus the module state they own.

⚠⚠ THIS MODULE MUST BE IMPORTED OR EVERY CONTROL ON THE PAGE IS DEAD.

`@callback` is dash's APP-INDEPENDENT registration: it puts the callback into a
module-level registry which Dash merges into the app inside `_setup_server()`
(dash.py:1533-1543) — at SERVER START, not at `Dash()` construction. A module
that defines callbacks and is never imported therefore contributes NOTHING, and
the failure is completely silent: the page renders perfectly, every button,
drawer, tab and pill is inert, and there is no exception and no log line.

`dashboard/app.py` imports this module explicitly, with that reason stated at the
import. Nothing else may be relied on to pull it in — in particular NOT
`dashboard/__init__.py`, which is docstring-only so that importing any one
dashboard submodule does not cost all of them.

`tests/test_dashboard_app.py::test_all_callbacks_reach_the_app` is the only guard
that exists for this. It asserts `app.callback_map` is EMPTY right after `Dash()`
and full only after `_setup_server()` — because checking immediately after
construction and concluding the callbacks were lost is the wrong reading.

⚠ THE SEVEN MODULE-LEVEL VALUES BELOW LIVE HERE, NOT IN app.py.

`_schedule_manager`, the two heartbeat paths, the three ASSET_* maps and
`_marquee_fp` are read by these callbacks and by nothing else. They cannot sit in
`app.py`, because `app.py` imports THIS module — so importing it back from here
would make the dependency circular. The one-way direction is
`app -> callbacks -> everything else`.

⚠ A REBUILD LOOKS EXACTLY LIKE A CLICK — `if not trig['value']`.

Buttons rebuilt inside re-rendered content come back with `n_clicks=0`. That
reset is a prop change, so Dash fires the callback from a click nobody made. A
real click reports `n_clicks >= 1` and a rebuild reports `0`, so the triggered
VALUE is the only way to tell them apart. Every pill and mode callback here
carries that guard, and `update_rv_window_overlay` is the one that closed the
loop: a phantom fire rewrote the store, which re-rendered the overlay, which
reset `n_clicks` again. The symptom was modes cycling at random whichever toggle
was pressed.

⚠ `rv-window-store` HAS TWO WRITERS, and that is why the Overlay declines some
rebuilds.

It is written by the overlay's pills and the Charts IV/RV bar (both
`allow_duplicate=True`), so a click on the Charts tab re-invokes a callback
belonging to a drawer on the Main tab. `tier-store` has one writer, the Overlay's
own Lookback bar. `update_overlay_section` refuses to rebuild when the RV window
is the SOLE trigger and the mode is not `iv`, and when the tier is the sole
trigger in `vvol` mode — sole, not `triggered[0]`, because if the asset or mode
moved in the same invocation the rebuild is genuinely needed.

⚠ `update_overlay_section` DELIBERATELY DOES NOT SKIP A CLOSED DRAWER. Content is
pre-rendered so that opening is instant. That is a requirement, not an oversight
waiting to be optimised away — see the box in `drawers.py`.
"""

import json
import logging

from dash import (
    html, Input, Output, State, callback, callback_context, no_update,
)

from market.scheduler import ScheduleManager
from market import iv_rules
from config.asset_config import (
    get_index_map, get_heavy_map, get_weight_map,
)
from services import heartbeat

from dashboard.theme import LEDGER, Z_DETAIL_PANEL, Z_DETAIL_TOGGLE, _error_panel
from dashboard.selectors import (
    DEFAULT_TIER, RV_PILLS, TIER_PILLS, rv_pill_id, tier_pill_id,
)
from dashboard.scores import build_scores_table_columns, get_latest_scores
from dashboard.reads import get_live_oi_alerts
from dashboard.charts import (
    build_ivrv_heatmap, create_bias_summary, create_heavy_summary,
    create_sentiment_history_chart, create_weighted_summary,
)
from dashboard.marquee import build_oi_live_section
from dashboard.panel import create_detail_panel
from dashboard.drawers import (
    build_combined_overlay, build_history_section_content,
)
from dashboard.layout import _build_health_group

logger = logging.getLogger(__name__)


# Module-level schedule manager for the header health indicator
try:
    _schedule_manager = ScheduleManager()
except FileNotFoundError:
    _schedule_manager = None

# Heartbeat file paths — owned by heartbeat.py, shared with the two writers.
#
# ⚠ THIS IS THE HALF THAT FAILS SILENTLY. _build_health_group catches
# FileNotFoundError and renders a red dot, so a path that disagrees with the
# writer's produces exactly the same output as a genuinely dead service. These
# were spelled out here and in the two engines, hand-synced across three files.
OI_HEARTBEAT_FILE = heartbeat.OI
OHLC_HEARTBEAT_FILE = heartbeat.OHLC

# Asset classification maps for the pie charts, from asset_config — which owns the
# CSV and the underlying_symbol key.
#
# They read no database — asset_config builds them once at its own import from the
# already-validated CSV — and the Charts callbacks below close over them directly.
ASSET_INDICES = get_index_map()
ASSET_HEAVY = get_heavy_map()
ASSET_WEIGHTS = get_weight_map()


@callback(
    Output('health-indicator', 'children'),
    Input('alerts-interval', 'n_intervals')
)
def update_health_indicator(_):
    # `should_run_now` composes `enabled` with the window — see the box in
    # scheduler.py for why no caller may do that composition itself.
    off_hours = bool(_schedule_manager) and not _schedule_manager.should_run_now()
    return [
        _build_health_group("OI", OI_HEARTBEAT_FILE, green_max=10, amber_max=120, off_hours=off_hours),
        _build_health_group("Px", OHLC_HEARTBEAT_FILE, green_max=10, amber_max=60, off_hours=off_hours),
    ]


# Callback to toggle tab content visibility (state preservation)
@callback(
    [Output('main-content', 'style'),
     Output('charts-content', 'style')],
    Input('tabs', 'value')
)
def switch_tab(tab):
    """Toggle visibility of tab content (all always mounted in DOM)."""
    hidden = {'display': 'none'}
    shown_main   = {'display': 'flex', 'flexDirection': 'column', 'flex': '1'}
    shown_charts = {'display': 'block', 'flex': '1', 'overflowY': 'auto'}
    return (
        shown_main   if tab == 'tab-main'   else hidden,
        shown_charts if tab == 'tab-charts' else hidden,
    )


# Callback to refresh table data and columns
@callback(
    [Output('scores-table', 'data'),
     Output('scores-table', 'columns')],
    Input('interval-component', 'n_intervals')
)
def refresh_table_data(n):
    """Refresh table data and columns every interval"""
    df_scores_current = get_latest_scores()
    return df_scores_current.to_dict('records'), build_scores_table_columns(df_scores_current)


# Write selected-asset-store from table row click
@callback(
    Output('selected-asset-store', 'data'),
    Input('scores-table', 'active_cell'),
    State('scores-table', 'derived_virtual_data'),
    prevent_initial_call=True
)
def update_selected_asset(active_cell, table_data):
    if not active_cell or not table_data:
        return no_update
    row = table_data[active_cell['row']]
    sym = row.get('underlying_symbol_raw')
    exp = row.get('expiry_raw')
    if not sym or not exp:
        return no_update
    return {'underlying_symbol': sym, 'expiry': exp}


# Toggle detail-panel-open store: arrowhead click flips, asset selection auto-opens
@callback(
    Output('detail-panel-open', 'data'),
    [Input('detail-panel-toggle', 'n_clicks'),
     Input('selected-asset-store', 'data')],
    State('detail-panel-open', 'data'),
    prevent_initial_call=True
)
def toggle_detail_panel(n_clicks, selected_asset, is_open):
    ctx = callback_context
    if not ctx.triggered:
        return no_update
    trigger = ctx.triggered[0]['prop_id']
    if 'detail-panel-toggle' in trigger:
        return not bool(is_open)
    if 'selected-asset-store' in trigger and selected_asset:
        return True
    return no_update


# Sync detail-panel-wrapper width and arrowhead position/character with panel state
@callback(
    [Output('detail-panel-wrapper', 'style'),
     Output('detail-panel-toggle', 'style'),
     Output('detail-panel-toggle', 'children')],
    Input('detail-panel-open', 'data')
)
def update_detail_panel_visibility(is_open):
    panel_base = {
        'position': 'fixed', 'right': '0', 'top': '72px',
        'height': 'calc(100vh - 72px)',
        'overflow': 'hidden', 'zIndex': str(Z_DETAIL_PANEL),
        'transition': 'width 0.2s ease',
        'backgroundColor': LEDGER['ink_000'],
        'borderLeft': f"1px solid {LEDGER['ink_200']}",
    }
    toggle_base = {
        'position': 'fixed', 'top': '50vh',
        'transform': 'translateY(-50%)', 'zIndex': str(Z_DETAIL_TOGGLE),
        'cursor': 'pointer', 'width': '14px', 'height': '44px',
        'display': 'flex', 'alignItems': 'center', 'justifyContent': 'center',
        'color': LEDGER['ink_500'], 'fontSize': '16px',
        'userSelect': 'none', 'transition': 'right 0.2s ease',
        'backgroundColor': LEDGER['ink_100'],
        'border': f"1px solid {LEDGER['ink_200']}",
        'borderRight': 'none', 'borderRadius': '2px 0 0 2px',
    }
    # The arrowhead points where the panel will MOVE on the next click. The panel
    # lives on the right edge: open -> clicking pushes it back out to the right (›);
    # closed -> clicking pulls it in from the right (‹).
    if is_open:
        return (
            {**panel_base, 'width': '40vw', 'overflowY': 'auto'},
            {**toggle_base, 'right': '40vw'},
            '›',
        )
    return (
        {**panel_base, 'width': '0'},
        {**toggle_base, 'right': '0px'},
        '‹',
    )


# Update detail panel content when selected asset changes
@callback(
    [Output('detail-panel', 'style'),
     Output('detail-panel', 'children')],
    Input('selected-asset-store', 'data'),
    State('scores-table', 'data'),
    prevent_initial_call=True
)
def update_detail_panel(selected_asset, table_rows):
    """
    Render the detail panel for the selected asset+expiry.

    THE ROW COMES FROM THE TABLE, NOT FROM A QUERY. This used to call
    get_latest_scores() and filter to one row — a full SQL join across every
    asset, plus get_shift_state_maps()'s three full-table queries, plus a
    view-model build over ~261 rows, to display ONE. Four queries per asset
    click; now zero, because the row is already in the browser.

    > `data`, NOT `derived_virtual_data`. update_selected_asset needs the latter
    > because active_cell gives a row index relative to the filtered/sorted view.
    > This lookup is by key, so it needs no index — and `data` is the unfiltered
    > table, which means filter and sort state cannot affect what the panel shows.

    > ⚠ BOTH KEYS. The table is keyed on (instrument, expiry), so matching on
    > underlying_symbol_raw alone would silently return whichever expiry sorted
    > first: the wrong walls, conviction and score under the right asset name,
    > with nothing raised.

    Verified before the switch: create_detail_panel renders BYTE-IDENTICALLY from
    either source for all 261 rows. Dash's serialiser turns NaN into None (630
    conversions, all in the five columns that are NULL with no live thesis) and
    numpy scalars into Python ones; the panel's _v() / _pct() helpers already test
    for both forms.

    Freshness: the table refreshes every 30s, so this row can be up to 30 seconds
    older than a fresh fetch. Accepted — the panel never auto-refreshes anyway (it
    renders only on selected-asset-store change), so it was already stale from the
    instant after a click. It also removes a real inconsistency, where the panel
    could show different numbers from the row that was just clicked.
    """
    if not selected_asset:
        return {'display': 'none'}, []
    sym = selected_asset.get('underlying_symbol')
    exp = selected_asset.get('expiry')
    if not sym or not exp:
        return {'display': 'none'}, []

    try:
        row_data = next(
            (r for r in (table_rows or [])
             if r.get('underlying_symbol_raw') == sym
             and r.get('expiry_raw') == exp),
            None,
        )
        if row_data is None:
            # Same empty path the DataFrame `row.empty` check used. No fallback
            # query — a second source of truth here is exactly what this removes.
            return {'display': 'none'}, []
        # INSIDE the try deliberately. This builds five cards that format nullable
        # values (Recent Alerts, Conviction, Total OI, GEX Proximity, IV Analysis)
        # and is by far the most failure-prone code here; it used to sit below the
        # handler, so a None strike aborted the callback and the panel silently kept
        # showing the previous asset instead of rendering the error.
        panel_content = create_detail_panel(row_data)
    except Exception as e:
        # {'display': 'block'} is load-bearing — it forces the panel open. Without
        # it the error renders inside a collapsed panel and the click looks ignored.
        logger.exception("update_detail_panel: failed to build the panel")
        return {'display': 'block'}, _error_panel("Detail panel", e)

    panel_style = {
        'padding': '16px',
        'backgroundColor': LEDGER['ink_000'],
        'borderRadius': '2px',
        'border': f"1px solid {LEDGER['ink_200']}",
        'display': 'block'
    }
    return panel_style, panel_content


# Toggle expandable History section
@callback(
    [Output('history-section-body', 'style'),
     Output('history-section-arrow', 'children')],
    Input('history-section-header', 'n_clicks'),
    State('history-section-body', 'style'),
    prevent_initial_call=True
)
def toggle_history_section(n_clicks, current_style):
    style = dict(current_style or {})
    if style.get('display') == 'block':
        style['display'] = 'none'
        arrow = '▼'
    else:
        style['display'] = 'block'
        arrow = '▲'
    return style, arrow


# Toggle expandable Overlay section
@callback(
    [Output('overlay-section-body', 'style'),
     Output('overlay-section-arrow', 'children')],
    Input('overlay-section-header', 'n_clicks'),
    State('overlay-section-body', 'style'),
    prevent_initial_call=True
)
def toggle_overlay_section(n_clicks, current_style):
    style = dict(current_style or {})
    if style.get('display') == 'block':
        style['display'] = 'none'
        arrow = '▼'
    else:
        style['display'] = 'block'
        arrow = '▲'
    return style, arrow


# ---- the Overlay's Lookback bar -------------------------------------------
#
# Which lookback the Overlay's OVERPRICED / UNDERPRICED markers are judged at.
# The pills live inside the Overlay's REBUILT content, so — exactly like the RV
# pills — a rebuild resets their n_clicks to 0 and the triggered-value guard is
# what tells it from a real click. The Overlay rebuilds when tier-store changes,
# so the lit pill follows the store with no separate styling callback.

def _tier_from_trigger(prefix):
    """The tier a pill click selected, or `no_update` if this was not a real click."""
    ctx = callback_context
    if not ctx.triggered:
        return no_update
    trig = ctx.triggered[0]
    # A real click reports n_clicks >= 1; a rebuild reports 0.
    if not trig['value']:
        return no_update
    return {tier_pill_id(prefix, t): t for t in TIER_PILLS}.get(
        trig['prop_id'].split('.')[0], no_update)


@callback(
    Output('tier-store', 'data'),
    [Input(tier_pill_id('overlay', t), 'n_clicks') for t in TIER_PILLS],
    prevent_initial_call=True
)
def update_tier_overlay(*_clicks):
    return _tier_from_trigger('overlay')


# Load History section content for selected asset+expiry
@callback(
    Output('history-section-content', 'children'),
    Input('selected-asset-store', 'data'),
    prevent_initial_call=True
)
def update_history_section(selected_asset):
    if not selected_asset:
        return html.Div(
            "Select an asset to see its history.",
            style={'color': LEDGER['ink_500'], 'fontStyle': 'italic',
                   'textAlign': 'center', 'padding': '20px',
                   'fontFamily': LEDGER['ff_display'], 'fontSize': '16px'}
        )
    underlying_symbol_raw = selected_asset.get('underlying_symbol')
    expiry_raw = selected_asset.get('expiry')
    if not underlying_symbol_raw or not expiry_raw:
        return html.Div("Missing asset/expiry info.",
                        style={'color': LEDGER['bear'], 'padding': '20px',
                               'fontFamily': LEDGER['ff_mono']})
    return build_history_section_content(underlying_symbol_raw, expiry_raw)


# Toggle overlay chart mode (Price+GEX vs IV/RV vs VoVol)
@callback(
    Output('overlay-mode-store', 'data'),
    [Input('overlay-price-btn', 'n_clicks'),
     Input('overlay-iv-btn',    'n_clicks'),
     Input('overlay-vvol-btn',  'n_clicks')],
    prevent_initial_call=True
)
def update_overlay_mode(price_clicks, iv_clicks, vvol_clicks):
    """
    These buttons live inside overlay-section-content, which re-renders whenever
    the asset, mode or RV window changes — and they are rebuilt with n_clicks=0.
    That reset is a prop change, so this callback fires again from a click that
    never happened. A real click reports n_clicks >= 1; a rebuild reports 0, so
    the triggered VALUE is the only reliable way to tell them apart.

    Never default to a mode for an unrecognised trigger — that turned every
    phantom fire into a silent switch.
    """
    ctx = callback_context
    if not ctx.triggered:
        return no_update
    trig = ctx.triggered[0]
    if not trig['value']:
        return no_update
    return {'overlay-price-btn': 'price', 'overlay-iv-btn': 'iv',
            'overlay-vvol-btn': 'vvol'}.get(trig['prop_id'].split('.')[0], no_update)


# Update RV window from overlay IV-mode buttons
@callback(
    Output('rv-window-store', 'data', allow_duplicate=True),
    [Input(rv_pill_id('overlay', w), 'n_clicks') for w in RV_PILLS],
    prevent_initial_call=True
)
def update_rv_window_overlay(*_clicks):
    """
    Same n_clicks-reset trap as update_overlay_mode, and this is the callback that
    closed the loop: a phantom fire here rewrote the store, which re-rendered the
    overlay, which reset n_clicks again.

    The id -> window map is generated from RV_PILLS, so it cannot fall out of
    step with the buttons that were rendered. Hand-written, a stale id is a
    button that renders, is clickable, and selects nothing.
    """
    ctx = callback_context
    if not ctx.triggered:
        return no_update
    trig = ctx.triggered[0]
    if not trig['value']:
        return no_update
    return {rv_pill_id('overlay', w): w for w in RV_PILLS}.get(
        trig['prop_id'].split('.')[0], no_update)


# Update RV window from bar chart buttons (Tab 2)
@callback(
    Output('rv-window-store', 'data', allow_duplicate=True),
    [Input(rv_pill_id('charts', w), 'n_clicks') for w in RV_PILLS],
    prevent_initial_call=True
)
def update_rv_window_charts(*_clicks):
    """Same guard — these pills share rv-window-store with the overlay ones."""
    ctx = callback_context
    if not ctx.triggered:
        return no_update
    trig = ctx.triggered[0]
    if not trig['value']:
        return no_update
    return {rv_pill_id('charts', w): w for w in RV_PILLS}.get(
        trig['prop_id'].split('.')[0], no_update)


# Load Overlay section content for selected asset+expiry, or when mode / RV window toggle fires
@callback(
    Output('overlay-section-content', 'children'),
    [Input('selected-asset-store', 'data'),
     Input('overlay-mode-store', 'data'),
     Input('rv-window-store', 'data'),
     Input('tier-store', 'data')],
    prevent_initial_call=True
)
def update_overlay_section(selected_asset, mode, rv_window, tier):
    """
    Rebuild the Overlay drawer for the selected asset, mode and RV window.

    ⚠ rv-window-store IS SHARED WITH THE CHARTS TAB. Both the overlay's own RV
    pills and the Charts IV/RV bar write it (update_rv_window_overlay /
    update_rv_window_charts, both allow_duplicate=True). So clicking 90d on the
    Charts tab re-invokes THIS callback for a drawer on the Main tab.

    In Price and VoVol mode rv_window reaches exactly one thing: the active styling
    of the four RV pills — and that bar is display:'none' outside IV mode. So the
    rebuild would run get_gex_level_history() and get_iv_history() and construct a
    whole figure in order to restyle four invisible buttons.

    The mirror case is already guarded: update_charts_ivrv_heatmap refuses to work
    unless its tab is showing. This is the same guard on the other side.

    SOLE trigger, not triggered[0]: if the asset or the mode changed in the same
    invocation the rebuild is genuinely needed, and only a lone RV-window change is
    skippable.

    No staleness results — entering IV mode fires this callback via
    overlay-mode-store and rebuilds with the store's current value, so the pills
    come up correctly styled.

    This deliberately does NOT skip when the drawer is closed. Content is
    pre-rendered so opening is instant, which is a requirement, not an accident.
    """
    mode = mode or 'price'
    rv_window = rv_window or iv_rules.SPREAD_RV_WINDOW
    tier = tier or DEFAULT_TIER

    triggers = {t['prop_id'].split('.')[0] for t in (callback_context.triggered or [])}
    if triggers == {'rv-window-store'} and mode != 'iv':
        return no_update

    # tier-store is written by the Overlay's own Lookback bar. The tier reaches
    # exactly one thing here: which per-tier z the IV alert markers are derived
    # from — and VoVol mode draws no markers at all (its Lookback bar is hidden).
    # Same shape as the rv-window guard above, and SOLE trigger for the same
    # reason: if the asset or the mode moved in the same invocation, the rebuild
    # is genuinely needed.
    if triggers == {'tier-store'} and mode == 'vvol':
        return no_update

    if not selected_asset:
        return no_update
    underlying_symbol_raw = selected_asset.get('underlying_symbol')
    expiry_raw = selected_asset.get('expiry')
    if not underlying_symbol_raw or not expiry_raw:
        return html.Div("Missing asset/expiry info.",
                        style={'color': LEDGER['bear'], 'padding': '20px',
                               'fontFamily': LEDGER['ff_mono']})
    return build_combined_overlay(underlying_symbol_raw, expiry_raw, mode,
                                  rv_window, tier)


# Callbacks for Charts tab — one callback builds all three pie sets from a SINGLE
# get_latest_scores() call.
@callback(
    [Output('bias-summary-charts', 'children'),
     Output('heavy-summary-charts', 'children'),
     Output('weighted-summary-charts', 'children')],
    Input('tabs', 'value')
)
def update_summary_charts(tab):
    """Build count / heavy / weighted pie sets in one pass from one scores fetch."""
    if tab != 'tab-charts':
        return no_update, no_update, no_update
    try:
        df = get_latest_scores()
        return (
            create_bias_summary(df, ASSET_INDICES),
            create_heavy_summary(df, ASSET_HEAVY),
            create_weighted_summary(df, ASSET_INDICES, ASSET_WEIGHTS),
        )
    except Exception as e:
        # The three builders catch internally and return their own panels now, so
        # a helper failing inside one of them never reaches here — only that pie
        # shows an error. What survives to this handler is a failure OUTSIDE them:
        # the frame fetch, or the module-level ASSET_* maps. That is whole-tab,
        # which is why the same panel is returned for all three outputs.
        logger.exception("update_summary_charts: failed before the pie builders ran")
        err = _error_panel("Charts tab — summary pies", e)
        return err, err, err


@callback(
    Output('sentiment-history-chart', 'children'),
    Input('tabs', 'value')
)
def update_history_chart(tab):
    """Update historical final score trend chart"""
    if tab != 'tab-charts':
        return no_update

    try:
        return create_sentiment_history_chart(ASSET_INDICES, ASSET_WEIGHTS)
    except Exception as e:
        # create_sentiment_history_chart catches and returns its own panel, so
        # what reaches here is a failure in this callback's own frame.
        logger.exception("update_history_chart: failed before the chart builder ran")
        return _error_panel("Charts tab — sentiment history", e)


@callback(
    Output('charts-ivrv-heatmap', 'children'),
    [Input('tabs', 'value'),
     Input('rv-window-store', 'data')],
)
def update_charts_ivrv_heatmap(tab, rv_window):
    """Update IV/RV ratio bar chart when Charts tab is selected or RV window changes"""
    if tab != 'tab-charts':
        return no_update
    try:
        return build_ivrv_heatmap(rv_window or iv_rules.SPREAD_RV_WINDOW)
    except Exception as e:
        logger.exception("update_charts_ivrv_heatmap(tab=%s, rv_window=%s): failed", tab, rv_window)
        return _error_panel("Charts tab — IV/RV heatmap", e)


# Marquee snap-fix: skip DOM rebuild when underlying data is unchanged across refreshes.
# Each callback fingerprints the fetched data and returns no_update on a hit.
_marquee_fp = {'oi': None}

def _fp(data):
    return json.dumps(data, sort_keys=True, default=str)


# Callback for live OI alerts bar (Main tab)
@callback(
    Output('oi-live-container', 'children'),
    [Input('tabs', 'value'),
     Input('alerts-interval', 'n_intervals')]
)
def update_oi_live(tab, n):
    """Refresh live OI alerts bar every 5 seconds when Main tab is active"""
    if tab != 'tab-main':
        return no_update
    fp = _fp(get_live_oi_alerts(minutes=30))
    if fp == _marquee_fp['oi']:
        return no_update
    _marquee_fp['oi'] = fp
    return build_oi_live_section()
