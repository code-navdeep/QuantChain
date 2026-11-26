"""
layout — the whole page, and the header health indicator.

`build_layout(df_scores)` returns every component the app mounts: the two
intervals, the five stores, the masthead, the tabs, the Scores table, the Charts
tab's chart slots, the two drawer shells, and the detail panel with its
arrowhead toggle.

⚠ IT IS PURE — FRAME IN, COMPONENT OUT. NO DATABASE IS READ HERE.

This was `app.layout = html.Div([...])` at module scope, fed by a module-level
`df_scores = get_latest_scores()` — a DATABASE READ AT IMPORT, whose only purpose
was to fill two lines below (the DataTable's `columns` and `data`). That read is
why importing the dashboard used to cost a database open, and why no pytest file
could import it. `create_app()` supplies the frame now.

⚠ THE OVERLAY'S PILLS ARE BUILT IN REBUILT CONTENT, AND GUARDED.

The Overlay's mode, RV and Lookback pills are built inside
`drawers.build_combined_overlay`, whose content is replaced on every selection. A
button rebuilt that way comes back with `n_clicks=0`, which Dash reads as a prop
change, so their callbacks carry the triggered-value guard: a real click reports
`n_clicks` of 1 or more, a rebuild reports exactly 0, and the callbacks ignore a
0. `tests/test_overlay_callbacks.py` pins both halves.

⚠ THE CHILDREN KEEP THEIR ORIGINAL INDENTATION, ON PURPOSE.

Everything from `html.Div([` to the closing `)` is one bracketed expression and
Python ignores indentation inside brackets. Re-indenting ~330 lines would bury a
structural change under pure whitespace and risk a transcription error for no
behavioural gain.

⚠ `detail-panel-toggle`'s INITIAL GLYPH MUST MATCH THE CLOSED STATE.

It renders before its callback first fires, so the literal here is what the user
sees on load. The arrowhead points WHERE THE PANEL WILL MOVE on the next click:
closed shows `‹` (click pulls it in from the right), open shows `›`.

⚠ THE TWO DRAWERS ARE INDEPENDENT FIXED ELEMENTS, not children of a shared
flex wrapper — so opening one can never move another. Each uses
`flexDirection: column` so its header rides up with the body as it expands
upward. The z-order comes from `theme`'s `Z_*` scale, never a bare literal.

────────────────────────────────────────────────────────────────────────────────
HEALTH INDICATOR
────────────────────────────────────────────────────────────────────────────────

`_build_health_group` renders one dot from a heartbeat file's mtime. It lives
here rather than with the callback that calls it because it is layout: it returns
components and reads no database.

⚠ A MISSING HEARTBEAT FILE IS A RED DOT, NOT A CRASH. `FileNotFoundError` is
caught and rendered as red with an em-dash age and a tooltip naming the path —
which is the honest reading, since a writer that has never run and one that died
are the same thing from here.

⚠ THE OFF-HOURS BRANCH ASKS `ScheduleManager.should_run_now()`, which composes
`enabled` with the window. No caller may do that composition itself — see the box
in `market/scheduler.py`. Off-hours short-circuits before the mtime is read, so a
stale file outside the collection window shows grey rather than red.
"""

import os
import time as _time_mod
from datetime import datetime

from dash import html, dcc, dash_table

from market import iv_rules

from dashboard.theme import (
    LEDGER, Z_DETAIL_PANEL, Z_DETAIL_TOGGLE, Z_DRAWER,
)
from dashboard.format import _format_age
from dashboard.selectors import DEFAULT_TIER
from dashboard.scores import build_scores_table_columns, _score_tint_rules


def build_layout(df_scores):
    """
    The whole page. Takes the initial scores frame; create_app() supplies it.

    This was `app.layout = html.Div([...])` at module scope, fed by a module-level
    `df_scores = get_latest_scores()` — A DATABASE READ AT IMPORT. That read was the
    only reason importing this module touched a database, and it existed to fill
    exactly two lines below: the DataTable's `columns` and `data`. Behind the
    factory now, so `import dashboard` costs nothing.

    > The children below keep their ORIGINAL indentation on purpose. Everything from
    > `html.Div([` to the closing `)` is one bracketed expression, and Python ignores
    > indentation inside brackets — so re-indenting 328 lines would have buried the
    > real change under pure whitespace and risked a transcription error, for no
    > behavioural gain. The diff shows the structural change and nothing else.
    """
    return html.Div([
    # Auto-refresh interval (30 seconds) for table
    dcc.Interval(
        id='interval-component',
        interval=30*1000,  # in milliseconds
        n_intervals=0
    ),

    # Alerts refresh interval (5 seconds)
    dcc.Interval(
        id='alerts-interval',
        interval=5*1000,  # in milliseconds
        n_intervals=0
    ),

    # Stores — at root level so they survive tab switches
    dcc.Store(id='overlay-mode-store', data='price'),
    dcc.Store(id='rv-window-store', data=iv_rules.SPREAD_RV_WINDOW),
    # Which lookback the Overlay's OVERPRICED / UNDERPRICED markers are judged
    # at — written by the Overlay's Lookback bar. Default 22, the shortest: a
    # lookback needs that many daily readings before it can produce one, so it is
    # the only one with data for the first several months.
    dcc.Store(id='tier-store', data=DEFAULT_TIER),
    dcc.Store(id='detail-panel-open', data=False),
    dcc.Store(id='selected-asset-store', data=None),

    html.Div([
        html.Div(id='health-indicator', className='qc-health'),

        html.Div([
            "Quant",
            html.Span("·", className='amp'),
            "Chain"
        ], className='qc-mark'),

        html.Div([
            html.A("ChorBazaar",
                href="https://chorbazaar.co.in",
                target="_blank",
                className='qc-chor-link')
        ], className='qc-masthead-right'),
    ], className='qc-masthead'),

    html.Div([
        dcc.Tabs(id="tabs", value='tab-main', children=[
            dcc.Tab(label='Main',   value='tab-main',   className='tab', selected_className='tab tab--selected'),
            dcc.Tab(label='Charts', value='tab-charts', className='tab', selected_className='tab tab--selected'),
        ])
    ], className='qc-tabs-wrap'),

    # Unified Main tab content
    html.Div(id='content-zone', style={
        'flex': '1', 'minHeight': '0', 'overflow': 'hidden',
        'display': 'flex', 'flexDirection': 'column',
    }, children=[

    html.Div(id='main-content', className='qc-tab-body', children=[

        html.Div(id='oi-live-container'),

        # Main flex row: table (bounded, independent scroll)
        html.Div([

            # Scores table — flex:1
            html.Div([
                dash_table.DataTable(
                    id='scores-table',
                    columns=build_scores_table_columns(df_scores),
                    hidden_columns=[
                        'underlying_symbol_raw', 'expiry_raw',
                        'combined_conviction',
                        'call_conviction', 'put_conviction',
                        'call_streak', 'put_streak',
                        'call_days_since_shift', 'put_days_since_shift',
                        '_abs_net', '_max_side', '_min_since',
                        'pcr', 'call_ratio', 'put_ratio',
                        'total_call_oi', 'total_put_oi',
                        'call_highest_strike', 'call_second_highest_strike',
                        'put_highest_strike', 'put_second_highest_strike',
                        'call_1st_offset', 'call_2nd_offset',
                        'put_1st_offset', 'put_2nd_offset',
                        'has_live_thesis',
                    ],
                    data=df_scores.to_dict('records'),
                    persistence=True,
                    persistence_type='session',
                    persisted_props=['sort_by', 'filter_query'],
                    # Default order, three keys on hidden helper columns built in
                    # scores.py: strongest net streak first, then the stronger
                    # single side, then the most recent shift. The Score this
                    # replaced (2026-11-14) was conviction weighted by urgency and
                    # freshness; both multipliers are gone. A hidden column can be
                    # sorted on — it is in the row data, it just has no cell.
                    sort_mode='multi',
                    sort_by=[{"column_id": "_abs_net", "direction": "desc"},
                             {"column_id": "_max_side", "direction": "desc"},
                             {"column_id": "_min_since", "direction": "asc"}],
                    style_table={
                        'overflowX': 'auto',
                        'backgroundColor': LEDGER['ink_050'],
                        'border': f"1px solid {LEDGER['ink_200']}",
                    },
                    # Layout only. Colour, borders, padding, typography and header
                    # alignment are owned by assets/ledger.css; per-column rules live
                    # in style_data_conditional (see the note there).
                    style_cell={
                        'minWidth': '80px',
                        'maxWidth': '150px',
                        'whiteSpace': 'normal',
                        'height': 'auto',
                    },
                    # style_cell_conditional applies to HEADER cells as well as data
                    # cells, so only properties that suit both belong here. Per-column
                    # typography lives in style_data_conditional below — putting it
                    # here would restyle the headers and undo their centering.
                    style_cell_conditional=[
                        {'if': {'column_id': 'Time'},  'whiteSpace': 'pre-line'},
                        {'if': {'column_id': 'Asset'}, 'whiteSpace': 'pre-line'},
                    ],
                    style_data_conditional=[
                        # Per-column typography, keyed by column_id — never by the
                        # positional column-N CSS classes, which shift whenever a
                        # column is added, removed or reordered.
                        {'if': {'column_id': 'Time'}, 'color': LEDGER['ink_500']},
                        {'if': {'column_id': 'Asset'},
                         'fontFamily': LEDGER['ff_display'], 'fontStyle': 'italic',
                         'fontSize': '17px', 'color': LEDGER['ink_900']},
                        {'if': {'column_id': 'Net streak'},
                         'fontFamily': LEDGER['ff_mono'], 'fontSize': '12px',
                         'fontVariantNumeric': 'tabular-nums',
                         'fontWeight': 600, 'letterSpacing': '0.06em'},
                        {'if': {'column_id': 'Streak'},
                         'fontFamily': LEDGER['ff_mono'], 'fontSize': '12px',
                         'fontVariantNumeric': 'tabular-nums'},
                        {'if': {'column_id': 'PCR'},
                         'fontFamily': LEDGER['ff_mono'], 'fontSize': '12px',
                         'fontVariantNumeric': 'tabular-nums', 'textAlign': 'right'},
                        {'if': {'column_id': 'DTE'},
                         'fontFamily': LEDGER['ff_mono'], 'fontSize': '12px',
                         'fontVariantNumeric': 'tabular-nums', 'textAlign': 'right'},
                        {'if': {'column_id': 'Since'},
                         'fontFamily': LEDGER['ff_mono'], 'fontSize': '12px',
                         'fontVariantNumeric': 'tabular-nums', 'textAlign': 'right'},

                        {'if': {'row_index': 'odd'},
                         'backgroundColor': LEDGER['ink_000']},

                        # Row tints, generated from
                        # bias.table_filter_queries('combined_conviction') — see
                        # _score_tint_rules. One tint per direction; the old three
                        # intensities went with the ±7/±3 strength bands.
                        *_score_tint_rules(),

                        {'if': {'state': 'active'},
                         'backgroundColor': 'rgba(212,165,116,0.22)',
                         'color': LEDGER['ink_900'],
                         'border': f"1px solid {LEDGER['amber']}"},
                        {'if': {'state': 'selected'},
                         'backgroundColor': 'rgba(212,165,116,0.22)',
                         'color': LEDGER['ink_900'],
                         'border': f"1px solid {LEDGER['amber']}"},
                    ],
                    page_action='none',
                    sort_action='native',
                    filter_action='native',
                    css=[{
                        'selector': '.show-hide',
                        'rule': 'display: none !important;'
                    }]
                )
            ], style={'flex': '1', 'minWidth': '0', 'overflowY': 'auto'}),

        ], style={'display': 'flex', 'gap': '0', 'alignItems': 'stretch',
                  'flex': '1', 'overflow': 'hidden', 'minHeight': '0'}),

    ], style={'display': 'flex', 'flexDirection': 'column', 'flex': '1'}),

    # Charts tab content
    html.Div(id='charts-content', className='qc-tab-body', children=[
            html.Div([
                html.H5("Net streak (Simple)"),
                html.Div(id='bias-summary-charts'),
                html.Hr(),

                html.H5("Net streak (Heavy)"),
                html.Div(id='heavy-summary-charts'),
                html.Hr(),

                html.H5("Net streak (Weighted)"),
                html.Div(id='weighted-summary-charts'),
                html.Hr(),

                html.H5("Sentiment (Weighted Net Streak)"),
                html.Div(id='sentiment-history-chart'),
                html.Hr(),

                html.H5("IV / RV Ratio"),
                html.Div(id='charts-ivrv-heatmap'),

            ], style={'padding': '28px'})
    ], style={'display': 'none'}),

    ]),  # end content-zone

    # Drawer zone — normal flow, expands upward to push content zone up
    html.Div(id='drawer-zone', style={
        'height': '40px', 'flexShrink': '0',
    }, children=[

        # History drawer — independent fixed element (left half). No shared wrapper,
        # so opening it can never move the Overlay drawer. flexDirection:column is
        # intentional: the header rides up with the body as the drawer expands upward.
        html.Div(id='history-section', className='qc-drawer qc-drawer--left', children=[
            html.Div(id='history-section-header', n_clicks=0, style={'height': '40px'}, children=[
                html.Span("H I S T O R Y"),
                html.Span("▼", id='history-section-arrow', className='qc-drawer-arrow')
            ]),
            html.Div(id='history-section-body', children=[
                html.Div(id='history-section-content')
            ], style={
                'display': 'none',
                'height': 'max(56vh, 590px)', 'overflowY': 'auto',
                'backgroundColor': LEDGER['ink_000'],
                'border': f"1px solid {LEDGER['ink_200']}",
                'borderTop': 'none',
                'padding': '16px',
                'color': LEDGER['ink_800']
            })
        ], style={
            'position': 'fixed', 'bottom': '0', 'left': '0', 'width': '50%',
            'display': 'flex', 'flexDirection': 'column',
            'zIndex': str(Z_DRAWER), 'backgroundColor': LEDGER['ink_000'],
        }),

        # Overlay drawer — independent fixed element (right half).
        html.Div(id='overlay-section', className='qc-drawer qc-drawer--right', children=[
            html.Div(id='overlay-section-header', n_clicks=0, style={'height': '40px'}, children=[
                html.Span("O V E R L A Y"),
                html.Span("▼", id='overlay-section-arrow', className='qc-drawer-arrow')
            ]),
            html.Div(id='overlay-section-body', children=[
                html.Div(id='overlay-section-content')
            ], style={
                'display': 'none',
                'height': 'max(56vh, 590px)', 'overflowY': 'auto',
                'backgroundColor': LEDGER['ink_000'],
                'border': f"1px solid {LEDGER['ink_200']}",
                'borderTop': 'none',
                'padding': '16px',
                'color': LEDGER['ink_800']
            })
        ], style={
            'position': 'fixed', 'bottom': '0', 'right': '0', 'width': '50%',
            'display': 'flex', 'flexDirection': 'column',
            'zIndex': str(Z_DRAWER), 'backgroundColor': LEDGER['ink_000'],
        }),

    ]),

    # Arrowhead toggle — position:fixed, slides in lockstep with detail panel
    html.Div(
        id='detail-panel-toggle',
        children='‹',   # panel starts closed; ‹ = "click to pull it in from the right"
        n_clicks=0,
        style={
            'position': 'fixed', 'right': '0px', 'top': '50vh',
            'transform': 'translateY(-50%)', 'zIndex': str(Z_DETAIL_TOGGLE),
            'cursor': 'pointer', 'width': '14px', 'height': '44px',
            'display': 'flex', 'alignItems': 'center', 'justifyContent': 'center',
            'color': LEDGER['ink_500'], 'fontSize': '16px',
            'userSelect': 'none', 'transition': 'right 0.2s ease',
            'backgroundColor': LEDGER['ink_100'],
            'border': f"1px solid {LEDGER['ink_200']}",
            'borderRight': 'none', 'borderRadius': '2px 0 0 2px',
        }
    ),

    # Detail panel — position:fixed on right edge, slides in/out
    html.Div([
        html.Div(id='detail-panel')
    ], id='detail-panel-wrapper', style={
        'position': 'fixed', 'right': '0', 'top': '72px',
        'height': 'calc(100vh - 72px)', 'width': '0',
        'overflow': 'hidden', 'zIndex': str(Z_DETAIL_PANEL),
        'transition': 'width 0.2s ease',
        'backgroundColor': LEDGER['ink_000'],
        'borderLeft': f"1px solid {LEDGER['ink_200']}",
    }),

], style={'display': 'flex', 'flexDirection': 'column', 'height': '100vh',
          'overflow': 'hidden', 'margin': '0', 'padding': '0'})


# Header health indicator (dual-engine heartbeat freshness)
def _build_health_group(label: str, path: str, green_max: float, amber_max: float, off_hours: bool):
    GREEN, AMBER, RED, GREY = LEDGER['bull'], LEDGER['amber_hot'], LEDGER['bear'], LEDGER['ink_500']

    tooltip = ""
    if off_hours:
        color, age_text, state = GREY, "OFF-HOURS", 'off'
    else:
        try:
            mtime = os.stat(path).st_mtime
            age = _time_mod.time() - mtime
            tooltip = f"Last heartbeat: {datetime.fromtimestamp(mtime).isoformat(timespec='seconds')}"
            if age < green_max:
                color, state = GREEN, 'green'
            elif age < amber_max:
                color, state = AMBER, 'amber'
            else:
                color, state = RED, 'red'
            age_text = _format_age(age)
        except FileNotFoundError:
            color, age_text, state = RED, "—", 'red'
            tooltip = f"Heartbeat file missing: {path}"

    return html.Div([
        html.Span(label, className='qc-health-label'),
        html.Span(className=f'qc-health-dot qc-health-dot--{state}',
                  style={'backgroundColor': color}),
        html.Span(age_text, className='qc-health-age'),
    ], title=tooltip, className='qc-health-group')
