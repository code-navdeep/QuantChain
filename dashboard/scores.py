"""
scores — the Scores table's data: the read, the view model, and the table's own
column typing and row tints.

⚠ THE READ/VIEW SEAM IS NOT WHERE THE NAMES SUGGEST.

`_build_scores_view_model` is called presentation and performs TWO further reads:
`get_name_map()` (asset_config) and `get_shift_state_maps()` (theses + alerts).
There are three readers in this file, not one. Any later move of the view half
into a view-only module has to deal with those two first — that, not the function
boundary, is the real seam.

⚠ `_query_latest_scores` HAS NO `try/except`, DELIBERATELY.

It is NOT in `reads.py`, whose stated rule is that every reader there is two-tier.
This one carries the `os.path.exists` guard and `db.read_only` but no handler at
all, so a failure reaches its caller. An empty scores table is not something to
render quietly past — it is the table. `dashboard/reads.py`'s docstring lists
the three read sites that deviate on purpose, and why.

The guard is still mandatory: `db.connect_ro` RAISES on a missing file, and this
runs on a cold start before the scorer has written anything.

⚠ ONE ROW PER (INSTRUMENT, EXPIRY) — about 252 rows for 84 instruments.

Every consumer must decide which it wants. The detail panel keys on
`underlying_symbol_raw` AND `expiry_raw`; the pies and the sentiment chart dedupe
to the front expiry first. Keying on symbol alone silently returns whichever
expiry sorted first — nothing raises, the panel just shows another expiry's walls
under the right asset name.
"""

import logging
import os
import sqlite3
from datetime import datetime, date

import pandas as pd

from store import db
from store import thesis_store
from store import alert_store
from market import bias
from config.asset_config import get_name_map
from dashboard.theme import LEDGER
from dashboard.reads import DB_PATH

logger = logging.getLogger(__name__)


def get_shift_state_maps():
    """
    Three bulk lookups powering the Scores table's Status and Alerts columns.

    Returns (status_map, today_map, alert_map), each keyed (underlying_symbol, expiry):
      status_map — a live (open) thesis exists on either side
      today_map  — a wall shift was recorded today
      alert_map  — any alert of any type fired today

    Three indexed queries per refresh. Absence from a map is the negative case.
    Both boundaries are computed here in IST, never with SQLite's UTC clock.
    """
    now = datetime.now()
    today_iso = now.date().isoformat()
    midnight_iso = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    try:
        return (thesis_store.get_status_map(),
                thesis_store.get_shift_dates_map(today_iso),
                alert_store.get_alert_dates_map(midnight_iso))
    except sqlite3.OperationalError as e:
        # Absence from these maps is the NEGATIVE case, so empty dicts make every
        # row read Status "None" / Alerts "No" — a positive false claim across the
        # whole table, not a visible gap. Worth saying out loud when it happens.
        logger.warning("get_shift_state_maps: database unavailable — %s", e)
        return {}, {}, {}
    except Exception:
        logger.exception("get_shift_state_maps: unexpected failure")
        return {}, {}, {}


# Columns that should be filtered as text by Dash's native filter UI.
# Everything else in the Scores DataFrame defaults to numeric typing — this
# is what lets `>5`, `<-3`, `=0` filter expressions work on score columns.
# Used by both the initial layout and the interval refresh callback so the
# typing can't drift between the two callsites.
_SCORES_TEXT_COLUMNS = {
    'Time', 'Asset', 'Net streak', 'Streak', 'Since',
    'Status', 'Alerts', 'underlying_symbol_raw', 'expiry_raw',
    'has_live_thesis',
}


def _score_tint_rules():
    """
    Row tints for the Scores table, one per direction, keyed on the hidden
    `combined_conviction` column.

    Until 2026-11-14 they were keyed on Score — conviction weighted by urgency and
    freshness — so that a stale story would not keep its row coloured. The score
    is gone with both multipliers; the staleness it encoded is now the visible
    `Since` column, and the tint follows the sign of the net conviction alone.

    Dash evaluates filter_query in the browser and cannot call bias.py at runtime,
    so the strings are generated here, at layout construction, from the same rule
    every other surface uses. `combined_conviction` is a HIDDEN column: it is in
    the row data, so the filter can read it even though no cell renders it.
    """
    fills = {
        bias.BULLISH: ('rgba(126,168,138,0.18)', LEDGER['ink_900'], LEDGER['bull']),
        bias.BEARISH: ('rgba(194,98,85,0.18)',  LEDGER['ink_900'], LEDGER['bear']),
        bias.NEUTRAL: (LEDGER['ink_050'],       LEDGER['ink_700'], None),
    }
    rules = []
    for direction, query in bias.table_filter_queries('combined_conviction'):
        background, text, accent = fills[direction]
        rule = {'if': {'filter_query': query},
                'backgroundColor': background, 'color': text}
        if accent:
            rule['borderLeft'] = f"3px solid {accent}"
        rules.append(rule)
    return rules


def build_scores_table_columns(df):
    """Build the typed columns list for the Scores DataTable from a scores DataFrame."""
    return [
        {"name": col, "id": col,
         "type": "text" if col in _SCORES_TEXT_COLUMNS else "numeric"}
        for col in df.columns
    ]


def _query_latest_scores():
    """
    READ half — the latest `component_scores` row per (asset, expiry).

    Returns the frame exactly as stored: real column names, real dtypes, no
    formatting and no derived display columns. An EMPTY DataFrame means one of
    three things, all normal: the database file is absent (cold start), the
    table is absent (scorer has never run), or no row survives `expiry >= today`.

    Pairs with `_build_scores_view_model`. `get_latest_scores` composes the two.

    Returns:
        DataFrame — raw component_scores columns, or empty.
    """
    # Query to get latest timestamp for each asset-expiry combination
    # Select all columns needed for table AND panel
    query = """
    SELECT
        cs.timestamp,
        cs.underlying_symbol,
        cs.expiry,
        cs.combined_conviction,
        cs.call_conviction,
        cs.put_conviction,
        cs.call_streak,
        cs.put_streak,
        cs.call_days_since_shift,
        cs.put_days_since_shift,
        cs.days_to_expiry,
        cs.pcr,
        cs.call_ratio,
        cs.put_ratio,
        cs.total_call_oi,
        cs.total_put_oi,
        cs.call_highest_strike,
        cs.call_second_highest_strike,
        cs.put_highest_strike,
        cs.put_second_highest_strike,
        cs.call_1st_offset,
        cs.call_2nd_offset,
        cs.put_1st_offset,
        cs.put_2nd_offset
    FROM component_scores cs
    INNER JOIN (
        SELECT underlying_symbol, expiry, MAX(timestamp) as max_timestamp
        FROM component_scores
        WHERE expiry >= ?
        GROUP BY underlying_symbol, expiry
    ) latest
    ON cs.underlying_symbol = latest.underlying_symbol
    AND cs.expiry = latest.expiry
    AND cs.timestamp = latest.max_timestamp
    ORDER BY cs.underlying_symbol, cs.expiry
    """

    # Guard, not decoration: this function has no try/except at all.
    # db.read_only RAISES on a missing file, where the old
    # `sqlite3.connect(DB_PATH)` silently CREATED one — so without this the
    # dashboard would crash on a cold start before the scorer has written
    # anything. Same os.path.exists guard every other reader in this file uses.
    if not os.path.exists(DB_PATH):
        return pd.DataFrame()

    # READ-ONLY. This was `with sqlite3.connect(DB_PATH) as conn`, which opened
    # read-WRITE for a pure SELECT and did NOT close — sqlite3's context manager
    # commits a transaction, it does not close the connection. Called every 30s
    # by the table refresh and again on every asset selection.
    with db.read_only(DB_PATH, timeout=10.0) as conn:
        table_exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='component_scores'"
        ).fetchone() is not None
        df = (pd.read_sql_query(query, conn, params=[date.today().isoformat()])
              if table_exists else pd.DataFrame())

    # Handle missing table or empty database - return empty DataFrame
    if len(df) == 0:
        return pd.DataFrame()

    return df


def _build_scores_view_model(df):
    """
    PRESENTATION half — turns the raw frame into the one every consumer reads.

    The Scores table, the detail panel and the Charts-tab pies all consume the
    FORMATTED frame, which is why this could not simply be deleted or deferred:
    `Time`, `Asset`, `PCR`, `DTE`, `Net streak`, `Streak`, `Since`, `Status`,
    `Alerts`, the hidden `*_raw` / `has_live_thesis` columns and the three hidden
    sort keys are all built here.

    > NOT pure presentation, despite the name. Two further reads happen below:
    > `get_name_map()` (asset_config) and `get_shift_state_maps()` (theses +
    > alerts). Any later move of this function into a view-only module has to
    > deal with those two first — they are the reason the read/view seam is not
    > simply this line.

    Args:
        df: non-empty raw frame from `_query_latest_scores`. Mutated in place
            and returned.
    """
    # Store original values for hidden columns (needed for lookups)
    df['underlying_symbol_raw'] = df['underlying_symbol']
    df['expiry_raw'] = df['expiry']

    # Load asset mapping
    asset_mapping = get_name_map()

    # Map underlying_symbol to asset_name
    df['underlying_symbol'] = df['underlying_symbol'].map(asset_mapping)

    # Format timestamp to dd/mm/yy on line 1, hh:mm on line 2
    df['timestamp'] = pd.to_datetime(df['timestamp']).dt.strftime('%d/%m/%y\n%H:%M')

    # Format expiry to dd/mm/yy
    df['expiry'] = pd.to_datetime(df['expiry']).dt.strftime('%d/%m/%y')

    # Combine asset name and expiry into single column with line break
    df['underlying_symbol'] = df['underlying_symbol'] + '\n' + df['expiry']

    # Status / Alerts from three bulk queries (was a ~500-file JSON scan)
    status_map, today_map, alert_map = get_shift_state_maps()

    def _status(sym, exp):
        """
        Today  — a wall shifted today.
        Older  — no shift today, but a thesis is still live on either side. A
                 PARTIALLY completed thesis counts as live: completion_partial
                 does not close anything, only a safe-wall completion_full does.
        None   — no live thesis: every story either fully completed or reversed.
        """
        if today_map.get((sym, exp)):
            return 'Today'
        return 'Older' if status_map.get((sym, exp)) else 'None'

    df['Status'] = [
        _status(sym, exp)
        for sym, exp in zip(df['underlying_symbol_raw'], df['expiry_raw'])
    ]
    df['Alerts'] = [
        'Yes' if alert_map.get((sym, exp)) else 'No'
        for sym, exp in zip(df['underlying_symbol_raw'], df['expiry_raw'])
    ]
    # Hidden. Lets the pie charts tell a neutral asset with two live theses that
    # cancel apart from one with no thesis at all. Attached per row HERE because
    # status_map is keyed (symbol, expiry) and the pies dedupe to the front expiry
    # later — looking it up by symbol alone afterwards would use the wrong expiry.
    df['has_live_thesis'] = [
        bool(status_map.get((sym, exp)))
        for sym, exp in zip(df['underlying_symbol_raw'], df['expiry_raw'])
    ]

    # Build Net streak column — combined_conviction is the two sides' signed
    # streaks averaged, so it reads in whole and half streaks (`BULL +1.5`).
    # One decimal, because .5 is the only fraction it can carry.
    def _fmt_net_streak(v):
        direction = bias.categorize_conviction(None if pd.isna(v) else v)
        if direction == bias.BULLISH:
            return f"BULL {v:+.1f}"
        if direction == bias.BEARISH:
            return f"BEAR {v:+.1f}"
        return 'NEUTRAL'
    df['Net streak'] = df['combined_conviction'].apply(_fmt_net_streak)

    # Build Streak column (sign from conviction direction, count from streak)
    def _fmt_streak_side(conv, streak):
        if pd.isna(streak):
            return '—'
        s = int(streak)
        if pd.isna(conv) or conv == 0:
            return str(s)
        return f"+{s}" if conv > 0 else f"-{s}"
    df['Streak'] = df.apply(
        lambda r: f"CE {_fmt_streak_side(r['call_conviction'], r['call_streak'])} / "
                  f"PE {_fmt_streak_side(r['put_conviction'], r['put_streak'])}",
        axis=1
    )

    # Build Since column — trading days since each side's wall last shifted, an
    # integer count: 0 today, 1 the next trading day, '—' when that side has no
    # live thesis (NULL). Replaces Confidence and Freshness (2026-11-14): the
    # freshness curve is gone, and the measurement it was built from is shown.
    # The column arrives as float because its NULLs make pandas widen it, so
    # the int() is what keeps a cell reading `3` rather than `3.0`.
    def _fmt_days(v):
        return '—' if pd.isna(v) else f"{int(v)}"
    df['Since'] = df.apply(
        lambda r: f"CE {_fmt_days(r['call_days_since_shift'])} / "
                  f"PE {_fmt_days(r['put_days_since_shift'])}",
        axis=1
    )

    # Three HIDDEN sort keys for the table's default order: the strongest net
    # streak first, the stronger single side as the tie-break, then the most
    # recent shift. Dash sorts on row data in the browser and cannot compute
    # them, so they are columns. `min` skips a NULL side; both NULL is NULL.
    df['_abs_net'] = df['combined_conviction'].abs()
    df['_max_side'] = df[['call_conviction', 'put_conviction']].abs().max(axis=1)
    df['_min_since'] = df[['call_days_since_shift', 'put_days_since_shift']].min(axis=1)

    # Build PCR column — inserted just before combined_conviction, the first
    # hidden column, so it stays the third visible column after Time and Asset.
    df.insert(
        df.columns.get_loc('combined_conviction'), 'PCR',
        df['pcr'].apply(lambda x: f'{x:.2f}' if (x is not None and not pd.isna(x) and x > 0) else '—')
    )

    # Rename and drop. days_to_expiry is never NULL, so it stays an integer
    # column and sorts numerically under its display name.
    df.rename(columns={
        'timestamp':      'Time',
        'underlying_symbol': 'Asset',
        'days_to_expiry': 'DTE',
    }, inplace=True)
    df.drop(columns=['expiry'], inplace=True)

    # Round all numeric columns to 2 decimal places
    numeric_cols = df.select_dtypes(include=['float64', 'float32']).columns
    df[numeric_cols] = df[numeric_cols].round(2)

    return df


def get_latest_scores():
    """
    Fetch the latest record for each asset-expiry combination

    Composition of the two halves — `_query_latest_scores` (read) and
    `_build_scores_view_model` (presentation). The contract is unchanged from
    when this was one function: same name, same empty-frame behaviour, same
    formatted columns, so every call site is untouched.

    Returns:
        DataFrame with latest scores for each underlying_symbol + expiry
    """
    df = _query_latest_scores()
    if len(df) == 0:
        return pd.DataFrame()
    return _build_scores_view_model(df)
