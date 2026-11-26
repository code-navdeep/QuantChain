"""
The overlay drawer's five callback guards, and its Lookback bar.

Four of them are the anti-phantom-click guards — the mode toggle, the two RV
bars and the Lookback pills; the fifth is the mode guard. NONE of the first
four had a test before 2026-08-07, and all of them fail silently — the
dashboard keeps rendering, it just behaves wrongly.

WHAT THE PHANTOM GUARDS ARE FOR. The eleven toggle buttons — three modes, four
RV pills, four Lookback pills — live inside overlay-section-content, which
update_overlay_section re-renders on every asset, mode, RV-window or lookback
change. Rebuilt buttons are NEW components carrying
`n_clicks=0`, and that is a prop change on an Input, so the button callbacks fire
from clicks that never happened:

    click IV/RV -> n_clicks 0->1 -> mode='iv'
                -> store changes -> overlay rebuilds
                -> buttons recreated with n_clicks=0
                -> 1->0 is a prop change -> the SAME callback fires again, value 0
                -> old code mapped prop_id to a mode regardless of value
                -> writes the mode again -> rebuild -> ...

With every button resetting at once, whichever fired last won: modes cycled at
random no matter which toggle was pressed.

`n_clicks=0` AND the value check are ONE mechanism, not two. The explicit 0 is
what makes a phantom distinguishable from a real click — a genuine click always
reports >= 1 — so it is what gives `if not trig['value']` something to test.
Remove either half and the cycling returns.

callback_context is driven directly here: dash reads ctx.triggered out of a
ContextVar (dash/_callback_context.py:62-82), so a test can set it.

THE LOOKBACK BAR (2026-11-26) — which lookback the Overlay's OVERPRICED /
UNDERPRICED markers are judged at. The tests at the end build the real drawer
from one synthetic GEX reading and an empty IV history, so no database is read:
the bar is mounted in all three modes and hidden only in VoVol, the lit pill
follows the tier, and the error path still carries its four ids. It is ONE thin
row across the top of the drawer, outside the column that holds the mode
buttons: stacked in that column it lifted those buttons by its height. The
chart is responsive=True, so it sizes itself to its space instead of drawing at
a fixed 700 × 450 over that column.
"""
import os
import sys

import pytest
from dash._callback_context import context_value
from dash._utils import AttributeDict
from dash import dcc, no_update
from dash.development.base_component import Component

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ⚠ dashboard.callbacks, NOT dashboard.app — and the monkeypatch below is why.
# A function resolves its globals in the module that DEFINES it, so once
# update_overlay_section moved here, patching `build_combined_overlay` on
# dashboard.app stopped reaching it. That failure is silent: the no_build fixture
# would leave the real builder in place, the guard tests would still pass on
# their no_update paths, and the rebuild tests would quietly open two databases.
from dashboard import callbacks as D
# The Overlay builder, for the Lookback bar tests. Its two readers are patched on
# THIS module for the same reason as above: it is where they are looked up.
from dashboard import drawers as DR
from dashboard.selectors import TIER_PILLS, tier_pill_id


def fire(*triggers):
    """Install a callback_context with these (prop_id, value) pairs."""
    context_value.set(AttributeDict(triggered_inputs=[
        {'prop_id': prop_id, 'value': value} for prop_id, value in triggers
    ]))


@pytest.fixture(autouse=True)
def clean_context():
    yield
    context_value.set({})


# ------------------------------------------------- phantom clicks: mode toggle
def test_real_click_switches_mode():
    fire(('overlay-iv-btn.n_clicks', 1))
    assert D.update_overlay_mode(0, 1, 0) == 'iv'


@pytest.mark.parametrize("phantom", [0, None])
def test_rebuild_does_not_switch_mode(phantom):
    """
    A rebuild reports n_clicks=0 (None if the prop were ever unset). Either way
    it is falsy, and falsy means "nobody clicked this".
    """
    fire(('overlay-iv-btn.n_clicks', phantom))
    assert D.update_overlay_mode(0, phantom, 0) is no_update


def test_unrecognised_trigger_never_defaults_to_a_mode():
    """
    The old code's `.get(prop_id, <default>)` turned every unrecognised fire into
    a silent mode switch. It must return no_update instead.
    """
    fire(('something-else.n_clicks', 1))
    assert D.update_overlay_mode(0, 0, 0) is no_update


def test_no_trigger_at_all_is_a_no_op():
    context_value.set(AttributeDict(triggered_inputs=[]))
    assert D.update_overlay_mode(0, 0, 0) is no_update


# --------------------------------------------- phantom clicks: the RV toggles
@pytest.mark.parametrize("callback,prefix", [
    (D.update_rv_window_overlay, 'overlay-rv'),
    (D.update_rv_window_charts, 'charts-rv'),
])
def test_rv_real_click_sets_the_window(callback, prefix):
    """
    Driven from RV_PILLS rather than a literal (22, 90, 180, 252): the shortest
    window IS the CM tenor, so it moved 22 -> 25 with it. A hardcoded list here
    would pass while the rendered buttons and the id->window map drifted
    together, which is the one drift worth catching.
    """
    for window in D.RV_PILLS:
        fire((f'{prefix}-{window}-btn.n_clicks', 1))
        assert callback(*[0] * len(D.RV_PILLS)) == window


@pytest.mark.parametrize("callback,prefix", [
    (D.update_rv_window_overlay, 'overlay-rv'),
    (D.update_rv_window_charts, 'charts-rv'),
])
def test_rv_rebuild_does_not_move_the_window(callback, prefix):
    """
    This is the callback that closed the loop: a phantom fire here rewrote the
    store, which re-rendered the overlay, which reset n_clicks again.
    """
    fire((f'{prefix}-90-btn.n_clicks', 0))
    assert callback(0, 0, 0, 0) is no_update


# ----------------------------------------------------------- the mode guard
ASSET = {'underlying_symbol': 'asset_13_IDX_I', 'expiry': '2026-08-25'}
TIER = D.DEFAULT_TIER


@pytest.fixture
def no_build(monkeypatch):
    """
    Replace the builder so these tests never touch a database. Returns a list that
    records each call, so "did it rebuild?" is directly observable.
    """
    calls = []
    monkeypatch.setattr(D, 'build_combined_overlay',
                        lambda *a, **k: calls.append(a) or 'BUILT')
    return calls


@pytest.mark.parametrize("mode", ['price', 'vvol'])
def test_rv_window_alone_does_not_rebuild_outside_iv_mode(no_build, mode):
    """
    rv-window-store is shared with the Charts tab, so clicking 90d there
    re-invokes this callback for a drawer on the Main tab. Outside IV mode
    rv_window reaches only the four RV pills' styling — and that bar is
    display:'none' — so the rebuild would run two queries and build a figure to
    restyle four invisible buttons.
    """
    fire(('rv-window-store.data', 90))
    assert D.update_overlay_section(ASSET, mode, 90, TIER) is no_update
    assert no_build == [], "rebuilt despite the guard"


def test_rv_window_does_rebuild_in_iv_mode(no_build):
    """The RV toggle's whole purpose in IV mode — it must still work."""
    fire(('rv-window-store.data', 90))
    assert D.update_overlay_section(ASSET, 'iv', 90, TIER) == 'BUILT'
    assert no_build[0] == ('asset_13_IDX_I', '2026-08-25', 'iv', 90, TIER)


@pytest.mark.parametrize("trigger", ['selected-asset-store.data',
                                     'overlay-mode-store.data'])
def test_asset_or_mode_change_always_rebuilds(no_build, trigger):
    fire((trigger, 'anything'))
    assert D.update_overlay_section(ASSET, 'price', 90, TIER) == 'BUILT'


def test_rv_window_with_a_co_trigger_still_rebuilds(no_build):
    """
    SOLE trigger, not triggered[0]. If the asset changed in the same invocation
    the rebuild is genuinely needed, whatever order dash lists the triggers in.
    """
    fire(('rv-window-store.data', 90), ('selected-asset-store.data', ASSET))
    assert D.update_overlay_section(ASSET, 'price', 90, TIER) == 'BUILT'


def test_guard_does_not_depend_on_the_drawer_being_open(no_build):
    """
    ⚠ The drawer's open/closed state is deliberately NOT an input here. Content is
    pre-rendered so opening is INSTANT — a requirement, not an oversight. Anyone
    "optimising" the closed case away breaks that, and this test says so.
    """
    fire(('selected-asset-store.data', ASSET))
    assert D.update_overlay_section(ASSET, 'price', TIER, TIER) == 'BUILT'


# --------------------------------------------------- the tier guard (fork C)
def test_tier_alone_does_not_rebuild_in_vvol_mode(no_build):
    """
    tier-store is written by the Overlay's own Lookback bar, so a tier change
    re-invokes this callback. The tier reaches exactly one thing here — which
    per-tier z the IV alert markers are derived from — and VoVol mode draws no
    markers at all (and hides the bar).
    """
    fire(('tier-store.data', 90))
    assert D.update_overlay_section(ASSET, 'vvol', 90, 90) is no_update
    assert no_build == [], "rebuilt for a tier that reaches nothing"


@pytest.mark.parametrize("mode", ['price', 'iv'])
def test_tier_DOES_rebuild_where_markers_are_drawn(no_build, mode):
    """
    ⚠ The converse, and the one that stops the guard being satisfied by never
    rebuilding. Price+GEX and IV both place IV alert markers, so both must
    follow the tier.
    """
    fire(('tier-store.data', 90))
    assert D.update_overlay_section(ASSET, mode, 90, 90) == 'BUILT'


def test_tier_with_a_co_trigger_still_rebuilds(no_build):
    """SOLE trigger, same rule as the RV-window guard beside it."""
    fire(('tier-store.data', 90), ('overlay-mode-store.data', 'vvol'))
    assert D.update_overlay_section(ASSET, 'vvol', 90, 90) == 'BUILT'


# ------------------------------------------- phantom clicks: the Lookback pills
def test_lookback_real_click_writes_the_store():
    """
    Driven from TIER_PILLS, so the rendered ids and the id->tier map are checked
    against one list rather than a literal that could drift with them.
    """
    for tier in TIER_PILLS:
        fire((f"{tier_pill_id('overlay', tier)}.n_clicks", 1))
        assert D.update_tier_overlay(*[0] * len(TIER_PILLS)) == tier


@pytest.mark.parametrize("phantom", [0, None])
def test_lookback_rebuild_does_not_move_the_tier(phantom):
    """
    The pills live in rebuilt content. A rebuild resets them to n_clicks=0, and a
    tier write would rebuild the Overlay again — the loop the RV guard closes.
    """
    fire((f"{tier_pill_id('overlay', 90)}.n_clicks", phantom))
    assert D.update_tier_overlay(*[0] * len(TIER_PILLS)) is no_update


def test_lookback_ignores_a_trigger_that_is_not_one_of_its_pills():
    fire(('overlay-rv-90-btn.n_clicks', 1))
    assert D.update_tier_overlay(*[0] * len(TIER_PILLS)) is no_update


# ------------------------------------------------- the Lookback bar, rendered
# One Rank-1 GEX reading — the shape get_gex_level_history returns — and no IV
# history. Every mode builds its chart from that, with no IV markers.
GEX_ROW = {'timestamp': '2026-11-25T10:00:00.000000', 'metric_type': 'abs_gamma',
           'rank': 1, 'strike_price': 100.0, 'regime': None,
           'spot_price': 100.0, 'distance_pct': 0.0}

LOOKBACK_IDS = {tier_pill_id('overlay', t) for t in TIER_PILLS}


def _walk(component):
    """Every Dash component in a tree, depth first."""
    yield component
    kids = getattr(component, 'children', None)
    if kids is None:
        return
    for kid in kids if isinstance(kids, (list, tuple)) else [kids]:
        if isinstance(kid, Component):
            yield from _walk(kid)


def _lookback_bar(tree):
    """The Div whose children include all four Lookback pills, or None."""
    for c in _walk(tree):
        kids = getattr(c, 'children', None)
        if isinstance(kids, (list, tuple)) and \
                LOOKBACK_IDS <= {getattr(k, 'id', None) for k in kids}:
            return c
    return None


def _lit(tree):
    """The tiers whose pill is drawn as selected (bold)."""
    return {t for t in TIER_PILLS for c in _walk(tree)
            if getattr(c, 'id', None) == tier_pill_id('overlay', t)
            and c.style.get('fontWeight') == 700}


@pytest.fixture
def overlay(monkeypatch):
    """
    build_combined_overlay over GEX_ROW and no IV history — no database read.
    Asserts the SUCCESS path ran: the error path carries the same bar, so a test
    that only looked for the bar would pass even if the drawer had failed.
    """
    monkeypatch.setattr(DR, 'get_gex_level_history', lambda *a, **k: [dict(GEX_ROW)])
    monkeypatch.setattr(DR, 'get_iv_history', lambda *a, **k: [])

    def build(mode, **kw):
        tree = DR.build_combined_overlay(ASSET['underlying_symbol'], ASSET['expiry'],
                                         mode=mode, **kw)
        assert any(isinstance(c, dcc.Graph) for c in _walk(tree)), (
            "the drawer fell into its error panel — the success path did not run")
        return tree
    return build


@pytest.mark.parametrize("mode,display", [('price', 'flex'), ('iv', 'flex'),
                                          ('vvol', 'none')])
def test_the_lookback_bar_is_mounted_in_every_mode_and_hidden_only_in_vvol(
        overlay, mode, display):
    """
    ⚠ Hidden, never removed. Price + GEX and IV / RV draw the markers the tier
    judges; VoVol draws none, so the bar is display:'none' there — but its four
    ids must stay in the layout, or update_tier_overlay points at components
    that do not exist (suppress_callback_exceptions is deliberately not set).
    """
    bar = _lookback_bar(overlay(mode))
    assert bar is not None, f"the Lookback bar is missing in {mode} mode"
    assert bar.style['display'] == display


def test_the_lit_pill_follows_the_tier(overlay):
    """The default lights the shortest lookback; a chosen tier lights itself alone."""
    assert _lit(overlay('price')) == {D.DEFAULT_TIER} == {22}
    assert _lit(overlay('price', tier=90)) == {90}
    assert _lit(overlay('iv', tier=252)) == {252}


def _button_column(tree):
    """The Div whose own children include the Price + GEX toggle — the toggle bar."""
    for c in _walk(tree):
        kids = getattr(c, 'children', None)
        if isinstance(kids, (list, tuple)) and \
                'overlay-price-btn' in {getattr(k, 'id', None) for k in kids}:
            return c
    return None


@pytest.mark.parametrize("mode", ['price', 'iv', 'vvol'])
def test_the_lookback_strip_is_a_thin_row_on_top_outside_the_button_column(overlay, mode):
    """
    ⚠ The column holding the mode buttons is stacked from the bottom, so every
    row added to it lifts those buttons by its height — four stacked pills lifted
    them ~140 px. One thin row on top lifts nothing. Move the pills back into the
    column and this fails.
    """
    tree = overlay(mode)
    strip = _lookback_bar(tree)
    assert strip is not None
    assert tree.children[0] is strip, "the strip is not the first thing in the drawer"
    assert strip.style['flexDirection'] == 'row', "the pills are not side by side"
    assert int(strip.style['height'].rstrip('px')) <= 30, "the strip is not thin"

    column = _button_column(tree)
    assert column is not None
    inside = {getattr(c, 'id', None) for c in _walk(column)} & LOOKBACK_IDS
    assert not inside, f"Lookback pills inside the mode-button column: {sorted(inside)}"

    # The chart row hands the strip's height back in VoVol, where it is hidden.
    full = 'calc(max(56vh, 590px) - 32px)'
    row_height = tree.children[1].style['height']
    assert (row_height == full) == (mode == 'vvol'), row_height


@pytest.mark.parametrize("mode", ['price', 'iv', 'vvol'])
def test_the_chart_sizes_itself_to_its_space(overlay, mode):
    """
    ⚠ responsive=True. With False the chart never measured its space: from page
    load until the window was first resized it drew at a fixed 700 × 450, ran
    over the right-hand column and hid the legend panel and the mode buttons.
    Set it back to False and this fails.
    """
    graphs = [c for c in _walk(overlay(mode)) if isinstance(c, dcc.Graph)]
    assert len(graphs) == 1
    assert graphs[0].responsive is True, "the chart does not size itself to its space"


@pytest.mark.parametrize("mode", ['price', 'iv', 'vvol'])
def test_the_error_path_still_carries_the_lookback_pills(monkeypatch, mode):
    """
    The toggle bar is built BEFORE the try so the except can return it. Without
    the pills there, a failed drawer would leave update_tier_overlay pointing at
    nothing, and a mode switch could not recover the drawer without a reload.
    """
    def _fail(*a, **k):
        raise RuntimeError("simulated read failure")

    monkeypatch.setattr(DR, 'get_gex_level_history', _fail)
    tree = DR.build_combined_overlay(ASSET['underlying_symbol'], ASSET['expiry'],
                                     mode=mode)
    assert not any(isinstance(c, dcc.Graph) for c in _walk(tree)), (
        "the drawer did not take its error path — the fixture is stale")
    assert _lookback_bar(tree) is not None, "the error path dropped the Lookback pills"
    assert tree.children[0] is _lookback_bar(tree), "the error path moved the strip off the top"
