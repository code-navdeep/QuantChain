"""
The dashboard app factory.

`create_app()` replaced a module scope that built the Dash app, set a Flask
secret key, called `sys.exit` on missing credentials, registered BasicAuth and a
Flask hook, read a database, and assigned a 328-line layout. All of it ran on
importing the module — `import dashboard` then, `from dashboard import app` since
the module moved into its own package.

THE FAILURE MODE THIS FILE EXISTS FOR IS SILENT. The 19 callbacks use dash's
app-independent `@callback`, which registers into a module-level registry that
Dash merges into the app inside `_setup_server()` (dash.py:1533-1543). If that
ever regresses — someone reverts one to `@app.callback`, or builds the app in a
way that misses the merge — the page renders perfectly and every control is dead.
No exception, no log line, nothing on screen. Only an assertion that the
callbacks actually land on the app can catch it.

Every test here builds the app from a SYNTHETIC frame, so no database is read.

One caveat, stated rather than glossed, exactly as in test_construction.py:
importing `dashboard` still runs its module-level `logging.basicConfig`, which
attaches a FileHandler to the real data/logs/dashboard.log. It is a log file, not
a database, so the suite's contract holds — but it is a write into data/.
Sanitising that is still outstanding: `logging.basicConfig` remains at
dashboard/app.py's module scope, so importing it still creates data/logs and
opens the handler.
"""
import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# D stays on app: create_app and DashboardCredentialsError are genuinely its own.
from dashboard import app as D
# build_layout is layout.py's. app calls it, but does not own it.
from dashboard import layout as LY
# ⚠ The detail-panel tests below drive dashboard.callbacks, not dashboard.app,
# and their monkeypatches MUST follow. update_detail_panel resolves
# create_detail_panel and get_latest_scores in ITS OWN module's globals, so
# patching app would leave the real create_detail_panel in place — three signal
# databases opened, and test_detail_panel_performs_no_database_read asserting
# nothing. The create_app tests keep using D: create_app stays in app.py.
from dashboard import callbacks as DC
from dash import _callback as _dash_callback

# The number is the mechanism, not the claim — the claim is that every @callback
# reaches the app, and it is expected to move when callbacks are added or removed.
EXPECTED_CALLBACKS = 19


@pytest.fixture
def preserve_callback_registry():
    """
    Snapshot and restore dash's global callback registry.

    _setup_server() POPS GLOBAL_CALLBACK_MAP into the app it is building and
    CLEARS GLOBAL_CALLBACK_LIST. Without this fixture, the first test to call it
    would consume the registry for the whole pytest session and every later app —
    in this file or any future one — would come up with zero callbacks and no
    error. Exactly the silent failure the file is here to detect, caused by the
    detector itself.
    """
    saved_map = dict(_dash_callback.GLOBAL_CALLBACK_MAP)
    saved_list = list(_dash_callback.GLOBAL_CALLBACK_LIST)
    try:
        yield
    finally:
        _dash_callback.GLOBAL_CALLBACK_MAP.clear()
        _dash_callback.GLOBAL_CALLBACK_MAP.update(saved_map)
        _dash_callback.GLOBAL_CALLBACK_LIST.clear()
        _dash_callback.GLOBAL_CALLBACK_LIST.extend(saved_list)


@pytest.fixture
def scores_frame():
    """One row shaped like get_latest_scores() output — the layout's only input."""
    return pd.DataFrame([{
        'Time': '06/08/26\n12:00', 'Asset': 'NIFTY\n25/08/26', 'PCR': '1.00',
        'DTE': 12, 'Net streak': 'BULL +1.0', 'Streak': 'CE 1 / PE 1',
        'Since': 'CE 0 / PE 0',
        'Status': 'Today', 'Alerts': 'No',
        'underlying_symbol_raw': 'asset_13_IDX_I', 'expiry_raw': '2026-08-25',
        'has_live_thesis': True,
    }])


@pytest.fixture
def credentials(monkeypatch):
    monkeypatch.setenv('DASHBOARD_USER', 'test-user')
    monkeypatch.setenv('DASHBOARD_PASSWORD', 'test-password')


# ------------------------------------------------------------ import is inert
def test_import_creates_no_app():
    """
    The point of the factory. A module-level `app` is what pinned 22 decorators to import
    time and made the file unsplittable.
    """
    assert not hasattr(D, 'app')


def test_import_reads_no_database():
    """
    `df_scores = get_latest_scores()` used to run at import — the only reason
    importing this module touched a database. It fed exactly two layout lines.
    """
    assert not hasattr(D, 'df_scores')


def test_factory_and_layout_are_exported():
    assert callable(D.create_app)
    assert callable(LY.build_layout)


# ------------------------------------------------------------- credentials
def test_missing_credentials_raise_rather_than_exit(monkeypatch):
    """
    This was a module-level `sys.exit(...)`, so importing this file could
    TERMINATE THE INTERPRETER — which is why the dashboard was never in the
    pytest suite. The fail-safe is unchanged; only its mechanism is catchable.

    SystemExit is asserted against explicitly: `pytest.raises(SystemExit)` would
    also pass for a raise, so proving the *absence* of the old behaviour needs
    its own branch.
    """
    monkeypatch.setenv('DASHBOARD_USER', '')
    monkeypatch.setenv('DASHBOARD_PASSWORD', '')
    try:
        D.create_app()
    except D.DashboardCredentialsError as exc:
        assert "DASHBOARD_USER and DASHBOARD_PASSWORD must be set" in str(exc)
    except SystemExit:
        pytest.fail("create_app still calls sys.exit — it must raise")
    else:
        pytest.fail("create_app accepted blank credentials")


@pytest.mark.parametrize("user,password", [
    ('', 'pw'), ('user', ''), ('   ', 'pw'), ('user', '   '),
])
def test_blank_or_whitespace_credentials_are_refused(monkeypatch, user, password):
    """Both are `.strip()`ed, so whitespace-only is as absent as empty."""
    monkeypatch.setenv('DASHBOARD_USER', user)
    monkeypatch.setenv('DASHBOARD_PASSWORD', password)
    with pytest.raises(D.DashboardCredentialsError):
        D.create_app()


def test_credential_check_precedes_the_database_read(monkeypatch):
    """
    ORDERING, preserved deliberately. The old module-level `sys.exit` sat ABOVE
    the module-level `get_latest_scores()`, so a misconfigured deployment died
    without touching a database. Moving the check below the fetch inside the
    factory would have been a silent behaviour change.
    """
    def _explode():
        raise AssertionError("get_latest_scores ran before the credential check")

    monkeypatch.setattr(D, 'get_latest_scores', _explode)
    monkeypatch.setenv('DASHBOARD_USER', '')
    monkeypatch.setenv('DASHBOARD_PASSWORD', '')
    with pytest.raises(D.DashboardCredentialsError):
        D.create_app()


# ------------------------------------------------------------- construction
def test_create_app_builds_without_a_database(credentials, scores_frame,
                                              preserve_callback_registry):
    """Passing df_scores means the factory never calls get_latest_scores()."""
    app = D.create_app(df_scores=scores_frame)
    assert app is not None
    assert app.layout is not None
    assert app.server.secret_key                      # set, and non-empty


def test_security_headers_hook_is_registered(credentials, scores_frame,
                                             preserve_callback_registry):
    """
    `_apply_security_headers` lost its `@app.server.after_request` decorator when
    `app` moved into the factory. It is a Flask hook with no app-independent
    form, so the factory must register it explicitly — and if that line is ever
    dropped, every CSP / X-Frame-Options / CORS header silently disappears from
    every response.
    """
    app = D.create_app(df_scores=scores_frame)
    hooks = app.server.after_request_funcs.get(None, [])
    assert any(f.__name__ == '_apply_security_headers' for f in hooks)


def test_the_assets_folder_is_the_projects_not_the_modules(credentials, scores_frame,
                                                           preserve_callback_registry):
    """
    ⚠ Dash computes assets_folder as the APP MODULE's directory joined with 'assets'
    (dash.py: os.path.join(flask.helpers.get_root_path(name), assets_folder)). When
    the dashboard moved from dashboard.py at the root into dashboard/app.py on
    2026-08-28, that default became dashboard/assets — which does not exist — and
    every stylesheet and font 404'd silently: the page rendered as bare HTML with
    every callback still working. Unseen until the first rebuild after the move, on
    2026-11-16, because nothing in the suite looked at where Dash would serve assets
    from. This does: the folder must be the project's, resolved from the working
    directory like every other path in the system, and it must hold the stylesheet.
    """
    app = D.create_app(df_scores=scores_frame)
    assert app.config.assets_folder == os.path.abspath('assets')
    assert os.path.isfile(os.path.join(app.config.assets_folder, 'ledger.css'))


# --------------------------------------------------------- the silent failure
def test_all_callbacks_reach_the_app(credentials, scores_frame,
                                     preserve_callback_registry):
    """
    THE ONE THAT MATTERS. Asserts the 19 `@callback` functions actually arrive on
    the app the factory builds.

    ⚠ THE FIRST HALF MUST RUN IN A SUBPROCESS, and that is not fastidiousness.

    The property is: importing `dashboard.app` — and NOTHING else — registers all
    19, because app.py imports `dashboard.callbacks` for that side effect alone.
    Delete that import and the page renders perfectly with every button, tab,
    drawer and pill inert; no exception, no log line.

    In-process it cannot be tested, because THIS FILE imports dashboard.callbacks
    itself (the detail-panel tests below drive it), so the registry is already
    full before any assertion here runs. Verified on 2026-08-29 by deleting the
    import from app.py: the old in-process form STILL PASSED. It had become blind
    to the one failure it exists to catch, the moment the callbacks moved out of
    app.py into their own module.

    The second half stays in-process: they are absent from `app.callback_map`
    immediately after `Dash()` — the merge happens in `_setup_server()`, at server
    start. A check written against the constructor alone reads zero and looks like
    a failure; that is exactly what the first draft of this verification got wrong.
    """
    import subprocess

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    probe = subprocess.run(
        [sys.executable, '-c',
         'import dash._callback as c; import dashboard.app; '
         'print(len(c.GLOBAL_CALLBACK_LIST))'],
        cwd=root, capture_output=True, text=True)
    assert probe.returncode == 0, f"importing dashboard.app failed:\n{probe.stderr}"
    registered = int(probe.stdout.strip().splitlines()[-1])
    assert registered == EXPECTED_CALLBACKS, (
        f"importing dashboard.app ALONE registered {registered} callbacks, "
        f"expected {EXPECTED_CALLBACKS}. app.py must import dashboard.callbacks "
        f"— without it every control on the page is dead and nothing says so.")

    pending = len(_dash_callback.GLOBAL_CALLBACK_MAP)
    assert pending == EXPECTED_CALLBACKS, (
        f"expected {EXPECTED_CALLBACKS} callbacks registered at import, got {pending}")

    app = D.create_app(df_scores=scores_frame)
    assert len(app.callback_map) == 0, "callbacks arrive at _setup_server, not Dash()"

    app._setup_server()
    assert len(app.callback_map) == EXPECTED_CALLBACKS

    # Spot-check the ids behind the controls a user actually touches. Substring,
    # not startswith: a multi-output callback is keyed
    # '..scores-table.data...scores-table.columns..', leading dots included.
    keys = set(app.callback_map)
    for output in ('scores-table.data', 'selected-asset-store.data',
                   'detail-panel.children', 'overlay-section-content.children',
                   'history-section-content.children', 'oi-live-container.children',
                   'health-indicator.children', 'tier-store.data'):
        assert any(output in k for k in keys), f"no callback wired to {output}"


# ----------------------------------------------------- the detail-panel lookup
#
# update_detail_panel used to call get_latest_scores() and filter to one row — a
# full SQL join over every asset, plus get_shift_state_maps()'s three full-table
# queries, plus a view-model build over ~261 rows, to display ONE. It now reads the
# row out of State('scores-table', 'data'), which the browser already holds.
#
# create_detail_panel is STUBBED in these tests. It reads gex_signals.db,
# iv_signals.db and alerts_oi.db for its GEX / IV / Recent Alerts cards, so calling
# it here would break the suite's no-production-database contract. Stubbing isolates
# the only thing that change touched — WHICH ROW is selected — and the rendering half was
# proven identical from either source across all 261 live rows before the switch.

TABLE_ROWS = [
    {'underlying_symbol_raw': 'asset_13_IDX_I', 'expiry_raw': '2026-08-11',
     'Asset': 'NIFTY\n11/08/26', 'combined_conviction': 1.0},
    {'underlying_symbol_raw': 'asset_13_IDX_I', 'expiry_raw': '2026-08-25',
     'Asset': 'NIFTY\n25/08/26', 'combined_conviction': -2.0},
    {'underlying_symbol_raw': 'asset_13_IDX_I', 'expiry_raw': '2026-09-29',
     'Asset': 'NIFTY\n29/09/26', 'combined_conviction': 3.0},
    {'underlying_symbol_raw': 'asset_25_NSE_EQ', 'expiry_raw': '2026-08-25',
     'Asset': 'ADANIENT\n25/08/26', 'combined_conviction': 4.0},
]


@pytest.fixture
def echo_panel(monkeypatch):
    """Replace the renderer with one that hands back the row it was given."""
    monkeypatch.setattr(DC, 'create_detail_panel', lambda row: [row])


def test_detail_panel_finds_the_row_by_symbol_and_expiry(echo_panel):
    style, children = DC.update_detail_panel(
        {'underlying_symbol': 'asset_25_NSE_EQ', 'expiry': '2026-08-25'}, TABLE_ROWS)
    assert style['display'] == 'block'
    assert children == [TABLE_ROWS[3]]


def test_detail_panel_discriminates_between_expiries_of_one_symbol(echo_panel):
    """
    ⚠ THE ONE TO KEEP. The table holds one row per (instrument, expiry) — ~261 rows
    for 86 instruments. Matching on underlying_symbol_raw alone would return
    whichever expiry sorted first, and the panel would render perfectly with another
    expiry's walls, conviction and score under the right asset name. Nothing raises.
    Only asking for each expiry in turn can catch it.
    """
    seen = []
    for expiry in ('2026-08-11', '2026-08-25', '2026-09-29'):
        _style, children = DC.update_detail_panel(
            {'underlying_symbol': 'asset_13_IDX_I', 'expiry': expiry}, TABLE_ROWS)
        assert children[0]['expiry_raw'] == expiry
        seen.append(children[0]['combined_conviction'])
    assert seen == [1.0, -2.0, 3.0], "expiries are not being discriminated"


def test_detail_panel_performs_no_database_read(echo_panel, monkeypatch):
    """
    The whole point of reading the row from the table. If anyone reintroduces a
    query here — as a fallback for a
    missing row, say — this fails.
    """
    def _boom():
        raise AssertionError("update_detail_panel queried the database")

    monkeypatch.setattr(DC, 'get_latest_scores', _boom)
    style, _children = DC.update_detail_panel(
        {'underlying_symbol': 'asset_13_IDX_I', 'expiry': '2026-08-25'}, TABLE_ROWS)
    assert style['display'] == 'block'


@pytest.mark.parametrize("selection,rows", [
    (None, TABLE_ROWS),
    ({}, TABLE_ROWS),
    ({'expiry': '2026-08-25'}, TABLE_ROWS),                    # no symbol
    ({'underlying_symbol': 'asset_13_IDX_I'}, TABLE_ROWS),     # no expiry
    ({'underlying_symbol': 'asset_999_NSE_EQ',
      'expiry': '2026-08-25'}, TABLE_ROWS),                    # unknown asset
    ({'underlying_symbol': 'asset_13_IDX_I',
      'expiry': '1999-01-01'}, TABLE_ROWS),                    # unknown expiry
    ({'underlying_symbol': 'asset_13_IDX_I', 'expiry': '2026-08-25'}, []),
    ({'underlying_symbol': 'asset_13_IDX_I', 'expiry': '2026-08-25'}, None),
])
def test_detail_panel_collapses_cleanly(echo_panel, selection, rows):
    """
    Every miss collapses the panel and raises nothing. `rows=None` matters: Dash
    supplies None for a State whose component has not rendered yet, so this is a
    real startup path, not a hypothetical.
    """
    style, children = DC.update_detail_panel(selection, rows)
    assert style == {'display': 'none'}
    assert children == []


# ------------------------------------------------------------------- layout
def test_build_layout_returns_a_component(scores_frame):
    """Pure: a frame in, a component out. No app, no database, no credentials."""
    layout = LY.build_layout(scores_frame)
    assert layout is not None
    assert hasattr(layout, 'children')


def test_build_layout_accepts_an_empty_frame():
    """
    Cold start: the scorer has never run, so get_latest_scores() returns an empty
    frame and the layout must still build — the table simply renders with no rows.
    """
    layout = LY.build_layout(pd.DataFrame())
    assert layout is not None
