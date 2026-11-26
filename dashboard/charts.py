"""
charts — the Charts tab: the twelve conviction pies, the IV/RV ratio bars, and
the weighted-sentiment history.

⚠ THE PURE HELPERS HERE DELIBERATELY DO NOT CATCH.

`_in_category`, `get_asset_weight` and `_bias_counts` each return a value that is
ALSO a legitimate normal result — `False` for "not in this index", `0.0` for "no
weight", `{}` for "no members". A handler returning those on failure makes a
defect and a normal absence the SAME VALUE, which is how an asset silently leaves
its pie, or a constituent's whole weight silently leaves a weighted sum, with
nothing on screen and nothing in any log.

They propagate to the three `create_*_summary` functions, which each keep their
own handler so a failed Heavy set is still distinguishable from a failed Weighted
one on screen. `_pie_summary` does not catch, for exactly that reason.

⚠ `get_historical_snapshots_with_index_scores` CATCHES `OperationalError` ONLY.

It is a database read but it also calls two of those non-catching helpers, so a
broad catch would turn a bad CSV value into an empty DataFrame and the sentiment
chart would render "no data" for what is actually a defect. That is why it is here
rather than in `reads.py`, whose rule is that every reader is two-tier.

⚠ EVERY PER-INSTRUMENT AGGREGATE MUST DEDUPE TO THE FRONT EXPIRY.

`get_latest_scores()` returns one row per (instrument, EXPIRY) — about 252 rows
for 84 instruments. The pies dedupe in `_pie_summary`; the sentiment chart dedupes
in SQL (`ORDER BY expiry ASC, timestamp DESC`, `rn = 1`). A new chart that skips
this is silently wrong rather than broken: it renders, with multi-expiry stocks
counted three times.
"""

import logging
import os
import sqlite3
from datetime import datetime, timedelta, date

import pandas as pd
import plotly.graph_objects as go
from dash import html, dcc

from store import db
from market import bias
from market import iv_rules
from config.asset_config import INDEX_NAMES, HEAVY_CATEGORIES, get_name_map
from dashboard.theme import LEDGER, _error_panel
from dashboard.selectors import _pill, rv_pill_id, RV_PILLS
from dashboard.reads import DB_PATH, get_all_latest_iv_ratios

logger = logging.getLogger(__name__)


# ============================================================================
# Membership and tallies — the non-catching core
# ============================================================================

def _in_category(symbol, category, category_map):
    """
    Is this asset tagged with this category? The ONE membership rule.

    `category_map` is a {symbol: 'A,B,C'} lookup from asset_config — either
    get_index_map() or get_heavy_map(); the two named wrappers below say which.
    A blank cell means "no membership" and is the normal path, not an error.

    This existed as two byte-identical copies, one per pie family. That is how the
    Simple and Heavy pies drift: a change to comma or whitespace handling applied
    to one and not the other silently moves which assets are counted in one set,
    and both keep rendering plausibly.

    NO try/except, deliberately — see the wrappers below.
    """
    raw = category_map.get(symbol, '')
    if not raw:
        return False
    return category in [c.strip() for c in raw.split(',')]


def asset_belongs_to_index(symbol, index_name, asset_indices):
    """
    Check if an asset belongs to a specific index (handles multiple indices).

    A named wrapper over _in_category, kept rather than inlined: the name is what
    says WHICH map is being asked about at each call site, and keeping it leaves
    get_historical_snapshots_with_index_scores — the sentiment chart, outside the
    pies — untouched.

    NO try/except, deliberately. A dict lookup and a str.split cannot fail
    transiently, so the only thing a handler here could catch is a defect — a
    non-string `index` value, or `asset_indices` arriving as None. Catching it
    and returning False dropped the asset from its index silently, undercounting
    the pie with no trace anywhere. It now propagates to create_bias_summary,
    which logs the traceback and renders an error panel.
    """
    return _in_category(symbol, index_name, asset_indices)


def asset_belongs_to_heavy(symbol, heavy_category, asset_heavy):
    """
    Check if an asset belongs to a specific heavy category (handles multiple).

    A named wrapper over _in_category — the byte-identical twin of
    asset_belongs_to_index until 2026-08-06, which is the duplication the pair
    existed to demonstrate.

    NO try/except — see asset_belongs_to_index. A blank cell is already the
    normal path via _in_category's guard; the handler was only reachable for a
    value that is not a string, and returning False for that shrank the Heavy
    pies silently. Propagates to create_heavy_summary.
    """
    return _in_category(symbol, heavy_category, asset_heavy)


def get_asset_weight(symbol, index_name, asset_weights):
    """
    Get asset weight in index from CSV data.

    NO try/except. 0.0 is a LEGITIMATE result — most assets carry no weight in
    most indices — so a handler returning 0.0 on failure made a defect and a
    normal absence the same value. In the weighted pies that silently removed a
    constituent's whole weight from the sum.
    """
    if symbol in asset_weights and index_name in asset_weights[symbol]:
        return asset_weights[symbol][index_name]
    return 0.0


def _bias_counts(df_scores, category, category_map, asset_weights=None):
    """
    Pie-slice tallies for ONE category — the single counting loop.

        asset_weights is None  -> tally 1 per member asset   (the count pies)
        asset_weights is a map -> tally that asset's weight  (the weighted pies)

    Returns {} when no asset is a member, which is the legitimate empty-pie
    result and what create_index_pie_chart renders its "No X data" state from.

    This was three copies of one loop: two differing only in which predicate they
    called, and a third that used the SAME predicate as the first and differed only
    in adding a weight instead of 1. Count-versus-weight is now one parameter
    rather than a third copy.

    Seeding 0 rather than 0.0 for the weighted case is immaterial — int + float is
    float.

    ⚠ A nan can no longer reach this sum. It used to: asset_config stored a blank
    CSV weight as nan, and anything + nan is nan, so one blank cell wiped out a
    whole slice. `_build_weight_map` gates on `> 0` since 2026-08-28, so a member
    with no usable weight now comes back as 0.0 and adds nothing — and
    create_index_pie_chart skips a zero-valued category, so it leaves no phantom
    slice either.

    NO try/except. {} is already the legitimate result above, so a handler
    returning {} on failure would make an empty pie and a broken pie identical.
    Propagates to whichever create_*_summary called it, which logs the traceback
    and renders the error panel.

    ⚠ IT DOES NOT DEDUPE. That is _pie_summary's job, once per pie set. Moving the
    dedupe in here would run it four times per set and, worse, split one
    responsibility across two functions.
    """
    counts = {}
    for _, row in df_scores.iterrows():
        symbol = row['underlying_symbol_raw']
        if not _in_category(symbol, category, category_map):
            continue
        key = bias.pie_category(row.get('combined_conviction'),
                                bool(row.get('has_live_thesis')))
        increment = (1 if asset_weights is None
                     else get_asset_weight(symbol, category, asset_weights))
        counts[key] = counts.get(key, 0) + increment
    return counts


def get_bias_chart_color(category):
    """Chart colour for a bias.PIE_* category, resolved against the LEDGER palette."""
    role = bias.PIE_COLOR_ROLES.get(category, 'ink_500')
    return LEDGER.get(role, LEDGER['ink_500'])


# ============================================================================
# The pies
# ============================================================================

def create_index_pie_chart(bias_counts, index_name):
    """Create a single pie chart for an index"""
    if not bias_counts:
        fig = go.Figure()
        fig.add_annotation(
            text=f"No {index_name.upper()} data",
            x=0.5, y=0.5, xref="paper", yref="paper",
            showarrow=False,
            font=dict(size=12, color=LEDGER['ink_500'], family=LEDGER['ff_ui'])
        )
        fig.update_layout(
            title=dict(
                text=f"<i>{index_name}</i>",
                x=0.5, xanchor='center',
                font=dict(family=LEDGER['ff_display'], size=20, color=LEDGER['ink_900'])
            ),
            showlegend=False, height=260,
            margin=dict(t=46, b=20, l=20, r=20),
            paper_bgcolor=LEDGER['ink_050'], plot_bgcolor=LEDGER['ink_050'],
        )
        return fig

    # Fixed order from bias.PIE_ORDER so slices don't reshuffle between refreshes.
    # Category keys are opaque — never parsed for their label.
    labels, values, colors = [], [], []
    for category in bias.PIE_ORDER:
        count = bias_counts.get(category)
        if not count:
            continue
        labels.append(bias.PIE_LABELS[category])
        values.append(count)
        colors.append(get_bias_chart_color(category))

    fig = go.Figure(data=[go.Pie(
        labels=labels,
        values=values,
        marker=dict(colors=colors, line=dict(color=LEDGER['ink_050'], width=2)),
        textinfo='percent+value',
        textposition='auto',
        textfont=dict(family=LEDGER['ff_mono'], size=11, color=LEDGER['ink_000']),
        hole=0.42,
        showlegend=False
    )])
    fig.update_layout(
        title=dict(
            text=f"<i>{index_name}</i>",
            x=0.5, xanchor='center',
            font=dict(family=LEDGER['ff_display'], size=20, color=LEDGER['ink_900'])
        ),
        showlegend=False, height=260,
        margin=dict(t=46, b=20, l=20, r=20),
        paper_bgcolor=LEDGER['ink_050'], plot_bgcolor=LEDGER['ink_050'],
    )

    return fig


def _pie_summary(df_scores, categories, count_fn, title_fn):
    """
    One row of four pies — the shared body of all three Charts-tab pie sets.

        categories  the vocabulary (INDEX_NAMES or HEAVY_CATEGORIES)
        count_fn    (df, category) -> slice tallies
        title_fn    (category)     -> the chart title

    IT DOES NOT CATCH, deliberately. Each create_*_summary keeps its own
    try/except so its own _error_panel label and logger message survive — that is
    what distinguishes a failed Heavy set from a failed Weighted one on screen,
    and collapsing the handler in here would make all three report identically.

    The dedupe stays here, once per pie set, exactly as before: front expiry per
    instrument, so a stock with number_expiries > 1 counts once.

    Empty frame returns the EMPTY STATE, on the normal path — never _error_panel.
    """
    if df_scores.empty:
        return html.Div("No data available")

    df_scores = df_scores.sort_values('expiry_raw').drop_duplicates(
        subset='underlying_symbol_raw', keep='first')

    charts = [
        dcc.Graph(figure=create_index_pie_chart(count_fn(df_scores, category),
                                                title_fn(category)),
                  style={'width': '25%', 'display': 'inline-block'})
        for category in categories
    ]
    return html.Div(charts, style={
        'display': 'flex',
        'justifyContent': 'space-between',
        'alignItems': 'center',
        'width': '100%'
    })


def create_bias_summary(df_scores, asset_indices):
    """Create 4 separate pie charts for NIFTY, BankNifty, Midcap, and Sensex indices"""
    try:
        # Count 1 per member asset; title is the index name as-is.
        return _pie_summary(
            df_scores, INDEX_NAMES,
            lambda df, category: _bias_counts(df, category, asset_indices),
            lambda category: category,
        )

    except Exception as e:
        # Receives anything raised by the Category C helpers below it, which no
        # longer catch. First frame up the stack that can return a component.
        logger.exception("create_bias_summary: failed to build the index pies")
        return _error_panel("Net streak (Simple) — index pies", e)


def create_heavy_summary(df_scores, asset_heavy):
    """Create 4 separate pie charts for Nifty/Bank/Midcap/Sensex heavy assets"""
    try:
        # HEAVY_CATEGORIES, not f"{index}_heavy" — the two vocabularies disagree
        # on NIFTY and BankNifty, and deriving one from the other empties those
        # two pies silently. See the ⚠ note in asset_config.
        return _pie_summary(
            df_scores, HEAVY_CATEGORIES,
            lambda df, category: _bias_counts(df, category, asset_heavy),
            lambda category: category.replace('_', ' ').title(),
        )

    except Exception as e:
        logger.exception("create_heavy_summary: failed to build the heavy pies")
        return _error_panel("Net streak (Heavy) — heavy-category pies", e)


def create_weighted_summary(df_scores, asset_indices, asset_weights):
    """Create 4 separate weighted pie charts for NIFTY, BankNifty, Midcap, and Sensex"""
    try:
        # Same vocabulary and same membership as the count pies — the ONLY
        # difference is the weight map, which makes _bias_counts tally each
        # asset's index weight instead of 1.
        return _pie_summary(
            df_scores, INDEX_NAMES,
            lambda df, category: _bias_counts(df, category, asset_indices,
                                              asset_weights),
            lambda category: f"{category} Weighted",
        )

    except Exception as e:
        logger.exception("create_weighted_summary: failed to build the weighted pies")
        return _error_panel("Net streak (Weighted) — weight-summed pies", e)


# ============================================================================
# IV/RV ratio bars
# ============================================================================

def build_ivrv_heatmap(rv_window=iv_rules.SPREAD_RV_WINDOW):
    """IV/RV ratio bar chart across all assets — shows more extreme side per asset"""

    _win_btn = _pill        # the shared pill; this bar rendered a size larger

    toggle_row = html.Div([
        html.Span("RV Window:", style={
            'fontSize': '11px', 'color': LEDGER['ink_500'],
            'fontFamily': LEDGER['ff_ui'], 'marginRight': '10px',
            'alignSelf': 'center',
        }),
        *[_win_btn(f'{w}d', rv_pill_id('charts', w), rv_window == w)
          for w in RV_PILLS],
    ], style={
        'display': 'flex', 'gap': '6px', 'alignItems': 'center',
        'marginBottom': '10px',
    })

    try:
        data = get_all_latest_iv_ratios()
        if not data:
            return html.Div([
                toggle_row,
                html.Div("No IV data available yet",
                         style={'color': LEDGER['ink_500'], 'fontStyle': 'italic', 'padding': '20px'}),
            ])

        asset_mapping = get_name_map()
        rv_col = f'rv_{rv_window}'

        asset_ratios = {}
        for d in data:
            sym = d['underlying_symbol']
            rv = d.get(rv_col)
            if rv is None or rv <= 0:
                continue  # no bar for this asset with the selected window
            call_iv = d.get('call_iv')
            put_iv = d.get('put_iv')

            call_ratio = (call_iv / rv) if call_iv else None
            put_ratio  = (put_iv  / rv) if put_iv  else None

            candidates = []
            if call_ratio:
                candidates.append(('CE', call_ratio, call_iv))
            if put_ratio:
                candidates.append(('PE', put_ratio, put_iv))
            if not candidates:
                continue

            best = max(candidates, key=lambda c: abs(c[1] - 1.0))
            label = asset_mapping.get(sym, sym)
            # No 'alert' key. It was written here and read nowhere in this file —
            # verified by grep before removal.
            asset_ratios[label] = {
                'ratio': best[1], 'side': best[0], 'iv': best[2], 'rv': rv,
            }

        if not asset_ratios:
            return html.Div([
                toggle_row,
                html.Div(f"No IV ratio data available for RV {rv_window}d window",
                         style={'color': LEDGER['ink_500'], 'fontStyle': 'italic', 'padding': '20px'}),
            ])

        sorted_assets = sorted(asset_ratios.items(), key=lambda x: x[1]['ratio'], reverse=True)
        labels = [a[0] for a in sorted_assets]
        ratios = [a[1]['ratio'] for a in sorted_assets]
        text_vals = [f"{r:.2f}x" for r in ratios]

        colors = []
        for r in ratios:
            if r > 1.3:
                colors.append(LEDGER['bear'])
            elif r > 1.1:
                colors.append('#d89b92')
            elif r > 0.9:
                colors.append(LEDGER['ink_500'])
            elif r > 0.7:
                colors.append('#a4c0ad')
            else:
                colors.append(LEDGER['bull'])

        chart_width = max(800, len(labels) * 25)

        fig = go.Figure(go.Bar(
            x=labels, y=[r - 1.0 for r in ratios], base=1.0, orientation='v',
            marker=dict(color=colors, line=dict(color=LEDGER['ink_050'], width=0.5)),
            customdata=text_vals,
            hovertemplate='%{x}<br>IV/RV: %{customdata}<extra></extra>',
        ))

        fig.add_hline(y=1.0, line_dash='dash', line_color=LEDGER['amber'], line_width=1)

        fig.update_layout(
            yaxis=dict(title=f'IV / RV ({rv_window}d) Ratio'),
            xaxis=dict(tickangle=-45, tickfont=dict(size=9, color=LEDGER['ink_700'])),
            width=chart_width,
            height=420,
            margin=dict(t=10, b=50, l=50, r=20),
            dragmode='pan',
        )

        return html.Div([
            toggle_row,
            html.Div(
                dcc.Graph(figure=fig, config={'displayModeBar': True},
                          style={'width': f'{chart_width}px'}),
                style={'overflowX': 'auto', 'border': f"1px solid {LEDGER['ink_200']}",
                       'background': LEDGER['ink_050'], 'borderRadius': '2px'}
            ),
        ])

    except Exception as e:
        # toggle_row is preserved deliberately — it carries the four RV-window pill
        # ids. Dropping them from the layout leaves update_rv_window_charts pointing
        # at components that do not exist, and suppress_callback_exceptions is
        # deliberately not set. The panel goes BESIDE the toggle, never instead of it.
        logger.exception("build_ivrv_heatmap(rv_window=%s): failed to build the IV/RV bars",
                         rv_window)
        return html.Div([toggle_row, _error_panel("Charts tab — IV/RV ratio bars", e)])


# ============================================================================
# Weighted sentiment history
# ============================================================================

_history_cache = {'data': None, 'ts': 0.0}
_HISTORY_CACHE_TTL = 30  # seconds


def get_historical_snapshots_with_index_scores(asset_indices, asset_weights):
    """
    Get historical snapshots at regular intervals and calculate the weighted average
    combined_conviction per index — the Sentiment Score.
    Optimized: SQL window functions do the 15-minute bucketing; result is cached for 30 seconds.

    Returns:
        DataFrame with columns: timestamp, nifty_score, banknifty_score, midcap_score
    """
    import time as _time

    try:
        now = _time.monotonic()
        if _history_cache['data'] is not None and (now - _history_cache['ts']) < _HISTORY_CACHE_TTL:
            return _history_cache['data']

        sql = """
        WITH bucketed AS (
            SELECT
                strftime('%Y-%m-%d %H:', timestamp) ||
                    printf('%02d', (CAST(strftime('%M', timestamp) AS INTEGER) / 15) * 15)
                    AS bucket,
                underlying_symbol,
                combined_conviction,
                ROW_NUMBER() OVER (
                    PARTITION BY
                        strftime('%Y-%m-%d %H:', timestamp) ||
                        printf('%02d', (CAST(strftime('%M', timestamp) AS INTEGER) / 15) * 15),
                        underlying_symbol
                    -- expiry first: rn=1 is the FRONT expiry's latest row. Ordering
                    -- by timestamp alone picked whichever expiry happened to be
                    -- written last, so a multi-expiry asset's line could hop
                    -- between expiries from one bucket to the next.
                    ORDER BY expiry ASC, timestamp DESC
                ) AS rn
            FROM component_scores
            WHERE timestamp >= ? AND expiry >= ?
        )
        SELECT bucket, underlying_symbol, combined_conviction
        FROM bucketed
        WHERE rn = 1
        ORDER BY bucket ASC
        """

        if not os.path.exists(DB_PATH):
            return pd.DataFrame()

        # READ-ONLY — was read-write and non-closing, same as get_latest_scores.
        with db.read_only(DB_PATH, timeout=10.0) as conn:
            df = pd.read_sql_query(sql, conn, params=[
                (datetime.now() - timedelta(days=30)).isoformat(),
                date.today().isoformat(),
            ])

        if df.empty:
            return pd.DataFrame()

        # INDEX_NAMES comes from asset_config at module scope. It was assigned locally
        # here, which SHADOWED the import for this whole function — the same trap
        # recorded for underlying_symbol in engine.py and for the analytics.temporal
        # names in oi.py. It is used below as DataFrame column labels, so a drift
        # between two definitions would corrupt the series, not just a label.

        # (symbol, index, weight) long table — membership AND weight>0, matching the
        # original per-row gate exactly. Built from the static asset config.
        wl_rows = []
        for symbol in df['underlying_symbol'].unique():
            for index_name in INDEX_NAMES:
                if asset_belongs_to_index(symbol, index_name, asset_indices):
                    w = get_asset_weight(symbol, index_name, asset_weights)
                    if w > 0:
                        wl_rows.append((symbol, index_name, w))
        weights_long = pd.DataFrame(wl_rows, columns=['underlying_symbol', 'index_name', 'weight'])

        all_buckets = sorted(df['bucket'].unique())
        if weights_long.empty:
            wide = pd.DataFrame(index=all_buckets, columns=INDEX_NAMES).fillna(0.0)
        else:
            merged = df.merge(weights_long, on='underlying_symbol', how='inner')
            merged['wscore'] = merged['combined_conviction'] * merged['weight']
            agg = (merged.groupby(['bucket', 'index_name'], as_index=False)
                         .agg(wsum=('wscore', 'sum'), wtot=('weight', 'sum')))
            agg['score'] = agg['wsum'] / agg['wtot']
            wide = (agg.pivot(index='bucket', columns='index_name', values='score')
                       .reindex(index=all_buckets, columns=INDEX_NAMES)
                       .fillna(0.0))

        result_df = pd.DataFrame({
            'timestamp': list(wide.index),
            'nifty_score': wide['NIFTY'].values,
            'banknifty_score': wide['BankNifty'].values,
            'midcap_score': wide['Midcap'].values,
            'sensex_score': wide['Sensex'].values,
        })
        _history_cache['data'] = result_df
        _history_cache['ts'] = now
        return result_df

    except sqlite3.OperationalError as e:
        # THE ONE EXCEPTION to the Category A shape — deliberately no `except
        # Exception` below it.
        #
        # This is a DB read, but it also calls two pure helpers that no longer
        # catch (asset_belongs_to_index, get_asset_weight). A broad catch here
        # would turn a bad CSV value into an empty DataFrame, and the sentiment
        # chart would render "no data" for what is actually a defect.
        #
        # So: a genuine database problem returns empty and stays quiet; anything
        # else propagates to create_sentiment_history_chart, which logs the
        # traceback and draws the error panel. Both intents survive.
        logger.warning("get_historical_snapshots_with_index_scores: "
                       "database unavailable — %s", e)
        return pd.DataFrame()


def create_sentiment_history_chart(asset_indices, asset_weights):
    """
    Sentiment Score chart — weighted average combined_conviction per index over time.
    Always shows all data with 15-minute resolution.
    """
    try:
        # Get ALL historical data
        df = get_historical_snapshots_with_index_scores(asset_indices, asset_weights)

        if df.empty or len(df) < 1:
            return html.Div([
                html.P("No historical data yet. Chart appears after collection begins.",
                       style={'textAlign': 'center', 'color': LEDGER['ink_500'],
                              'fontStyle': 'italic', 'padding': '40px',
                              'fontFamily': LEDGER['ff_display'], 'fontSize': '16px'})
            ])

        df['timestamp'] = pd.to_datetime(df['timestamp'])

        # 3-trading-day initial viewport (all data still plotted; pan to see older days)
        def _last_n_trading_days(n):
            days, d = [], datetime.now().date()
            while len(days) < n:
                if d.weekday() < 5:
                    days.append(d)
                d -= timedelta(days=1)
            return sorted(days)

        from datetime import time as _dtime
        viewport_days = _last_n_trading_days(3)
        x_start_dt = datetime.combine(viewport_days[0], _dtime(9, 15))
        x_end_dt   = datetime.now() + timedelta(minutes=30)

        # Custom tick labels covering full 30-day data range so they stay correct when panning.
        # All ticks show time only. Date is added via annotation below the axis at 09:15.
        all_data_days = _last_n_trading_days(30)
        tickvals, ticktext, date_annotations = [], [], []
        for day in all_data_days:
            t = datetime.combine(day, _dtime(9, 15))
            while t.time() <= _dtime(13, 15):
                tickvals.append(t)
                ticktext.append(t.strftime('%H:%M'))
                if t.time() == _dtime(9, 15):
                    date_annotations.append(dict(
                        x=t, y=-0.07, xref='x', yref='paper',
                        text=t.strftime('%d %b'),
                        showarrow=False,
                        font=dict(family=LEDGER['ff_mono'], size=9, color=LEDGER['ink_500']),
                        xanchor='center', yanchor='top'
                    ))
                t += timedelta(hours=2)

        fig = go.Figure()

        fig.add_trace(go.Scatter(
            x=df['timestamp'], y=df['nifty_score'],
            mode='lines+markers', name='NIFTY',
            line=dict(color=LEDGER['amber'], width=2),
            marker=dict(color=LEDGER['amber'], size=5),
            hovertemplate='<b>NIFTY</b>  %{x|%d %b %H:%M}  %{y:.2f}<extra></extra>'
        ))
        fig.add_trace(go.Scatter(
            x=df['timestamp'], y=df['banknifty_score'],
            mode='lines+markers', name='BankNifty',
            line=dict(color=LEDGER['violet'], width=2),
            marker=dict(color=LEDGER['violet'], size=5),
            hovertemplate='<b>BankNifty</b>  %{x|%d %b %H:%M}  %{y:.2f}<extra></extra>'
        ))
        fig.add_trace(go.Scatter(
            x=df['timestamp'], y=df['midcap_score'],
            mode='lines+markers', name='Midcap',
            line=dict(color=LEDGER['teal'], width=2),
            marker=dict(color=LEDGER['teal'], size=5),
            hovertemplate='<b>Midcap</b>  %{x|%d %b %H:%M}  %{y:.2f}<extra></extra>'
        ))
        fig.add_trace(go.Scatter(
            x=df['timestamp'], y=df['sensex_score'],
            mode='lines+markers', name='Sensex',
            line=dict(color=LEDGER['bull'], width=2),
            marker=dict(color=LEDGER['bull'], size=5),
            hovertemplate='<b>Sensex</b>  %{x|%d %b %H:%M}  %{y:.2f}<extra></extra>'
        ))

        fig.add_hline(y=0, line_dash="dot", line_color=LEDGER['ink_500'], opacity=0.5)

        fig.update_layout(
            xaxis=dict(
                type='date',
                range=[x_start_dt.strftime('%Y-%m-%d %H:%M:%S'),
                       x_end_dt.strftime('%Y-%m-%d %H:%M:%S')],
                tickvals=tickvals,
                ticktext=ticktext,
                tickfont=dict(family=LEDGER['ff_mono'], size=11),
                tickangle=0,
                title='',
                rangebreaks=[
                    dict(bounds=["sat", "mon"]),
                    dict(bounds=[15.5, 9.25], pattern="hour")
                ]
            ),
            yaxis=dict(title='Weighted Net Streak'),
            legend=dict(
                orientation="h", yanchor="bottom", y=1.02,
                xanchor="left", x=0,
            ),
            annotations=date_annotations,
            dragmode='pan',
            hovermode='x unified',
            height=600,
            margin=dict(t=20, b=75, l=60, r=40),
            showlegend=True,
        )

        return dcc.Graph(
            figure=fig,
            config={'displayModeBar': True, 'scrollZoom': True},
            style={'width': '100%', 'height': '650px'}
        )

    except Exception as e:
        # Reachable from get_historical_snapshots_with_index_scores re-raising a
        # non-sqlite3 exception — that re-raise exists so the failure lands here
        # instead of collapsing into an empty series that renders as "no data".
        logger.exception("create_sentiment_history_chart: failed to build the sentiment chart")
        return _error_panel("Sentiment — weighted net-streak history", e)
