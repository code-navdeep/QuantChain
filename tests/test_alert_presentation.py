"""
How an alert READS — on all three surfaces that render one.

The marquee badge, that badge's hover tooltip, and the Telegram push all show the
same alert. They are tested together, in one file, because the defect this
replaced was exactly that they drifted: each spoke its own vocabulary and
punctuated itself differently, so one event read three ways.

WHAT THIS PINS

  * **Trading language, not system vocabulary.** "THESIS COMPLETED — FULLY"
    required knowing what a thesis is and never said whether the event was an
    entry or an exit. A completion IS an exit.
  * **The badge is about an ASSET, not a wall** — glyph, name, expiry. No side,
    no strike.
  * **One punctuation scheme**, on the tooltip and the Recent Alerts card: pipes
    separate data points, a hyphen joins a label to its value, values in
    brackets. No dots, no arrows.
  * **The critical LEVEL, never the price.** `price → CRIT` showed two numbers
    and made the reader pick.
  * **Telegram's `<pre>` constraints**: no bold inside it (Telegram ignores
    nested entities there), and every line narrow enough not to wrap on a phone —
    the assumption that sank the previously rejected design.

`which` alerts the marquee shows is a different question, and lives in
`tests/test_alert_time_window.py`.

No app is served and no database is read.

Run:  venv/bin/python -m pytest tests/test_alert_presentation.py -q
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# theme.py OWNS the alert naming (ALERT_DISPLAY / ALERT_MARQUEE) and the palette;
# format.py owns _badge_expiry. The marquee and panel builders this file drives
# are imported locally as MQ and PN, below.
from dashboard import theme as D  # noqa: E402
from dashboard import format as FMT  # noqa: E402
from services import hit_trigger_daemon as H  # noqa: E402
from market.levels import (  # noqa: E402
    COMPLETION_PARTIAL, COMPLETION_FULL, INVALIDATION, ENTRY_SIGNAL, RANGE_ENTRY,
    SAFE, RISKY,
)

ALL_TYPES = [COMPLETION_PARTIAL, COMPLETION_FULL, INVALIDATION,
             ENTRY_SIGNAL, RANGE_ENTRY]


def _alert(**over):
    """One level alert. Override anything; pass None to drop a field."""
    a = dict(
        underlying_symbol='asset_1_NSE_EQ', symbol='RELIANCE',
        expiry='2026-08-25', side='call', strike=22800.0,
        alert_type=COMPLETION_FULL, oi_rank='1st_highest', label=SAFE,
        critical_level=22775.00, price=22797.40, conviction=2.1,
        timestamp='2026-08-25T14:22:31.000000',
    )
    a.update(over)
    return a


def _reversal(**over):
    """A reversal carries no wall, no level, no price and no conviction."""
    return _alert(alert_type=INVALIDATION, strike=None, oi_rank=None,
                  label=None, critical_level=None, price=None,
                  conviction=None, **over)


def _text(node):
    """Every string in a component tree, flattened and joined."""
    out = []

    def walk(n):
        if isinstance(n, str):
            out.append(n)
            return
        if isinstance(n, (list, tuple)):
            for item in n:
                walk(item)
            return
        children = getattr(n, 'children', None)
        if children is not None:
            walk(children)

    walk(node)
    return " ".join(out)


# ============================================================================
# The badge
# ============================================================================
@pytest.fixture
def marquee(monkeypatch):
    """
    Render the real marquee from fixture rows — no database is touched.

    ⚠ PATCHED ON dashboard.marquee, NOT dashboard.app. build_oi_live_section
    resolves these two names in ITS OWN module globals, so patching app's
    re-exported copies does not reach it — the real reader would run, return
    nothing, and every assertion below would fail on an empty marquee.
    """
    from dashboard import marquee as MQ

    def _build(rows):
        monkeypatch.setattr(MQ, 'get_live_oi_alerts', lambda **k: rows)
        monkeypatch.setattr(MQ, 'get_name_map',
                            lambda: {'asset_1_NSE_EQ': 'RELIANCE'})
        return MQ.build_oi_live_section()
    return _build


def _badges(section):
    """Every badge component in the rendered marquee."""
    found = []

    def walk(n):
        if isinstance(n, (list, tuple)):
            for item in n:
                walk(item)
            return
        if getattr(n, 'className', None) == 'qc-badge':
            found.append(n)
        children = getattr(n, 'children', None)
        if children is not None:
            walk(children)

    walk(section)
    return found


def test_the_badge_carries_glyph_name_and_expiry_only(marquee):
    """
    ⚠ THE ONE TO KEEP for the badge. It read `RELIANCE Call 22800` — naming a
    WALL when the badge is about an ASSET. Side and strike are detail, and at
    marquee scroll speed they are noise.
    """
    badge = _badges(marquee([_alert()]))[0]
    text = _text(badge)

    assert 'RELIANCE' in text
    assert '25Aug' in text, "the fixture expires 2026-08-25"
    assert 'Call' not in text and 'CALL' not in text, "the side must not be on the badge"
    assert '22800' not in text and '22,800' not in text, "the strike must not be either"


@pytest.mark.parametrize("atype, glyph", [
    (ENTRY_SIGNAL, '▲'), (RANGE_ENTRY, '▲'),
    (INVALIDATION, '‖'),
    (COMPLETION_PARTIAL, '✓'), (COMPLETION_FULL, '✓'),
])
def test_the_glyph_encodes_the_type(marquee, atype, glyph):
    """
    An arrow is an entry, parallel pipes a reversal, a checkmark an exit. The old
    set (◈ ✦ ▼ ▲ ●) encoded none of this — nothing about ◈ versus ✦ said which
    was the partial one.
    """
    assert glyph in _text(_badges(marquee([_alert(alert_type=atype)]))[0])


def test_partial_and_full_share_a_glyph_but_not_a_colour():
    """
    Both are exits, so both are checkmarks; the COLOUR says how far the move got.
    Red for part done, green for complete.
    """
    partial_glyph, partial_colour = D.ALERT_MARQUEE[COMPLETION_PARTIAL]
    full_glyph, full_colour = D.ALERT_MARQUEE[COMPLETION_FULL]

    assert partial_glyph == full_glyph == '✓'
    assert partial_colour == D.LEDGER['bear']
    assert full_colour == D.LEDGER['bull']


def test_entry_and_range_entry_are_indistinguishable_on_the_badge():
    """
    Deliberate: both are entries. The tooltip's Type row is what tells them
    apart, which is why that row survives even though the glyph encodes the type
    for the other three.
    """
    assert D.ALERT_MARQUEE[ENTRY_SIGNAL] == D.ALERT_MARQUEE[RANGE_ENTRY]


def test_the_badge_expiry_is_compact():
    """
    `28Aug`, not `28 Aug`. A multi-expiry asset produces several badges, so the
    expiry has to fit inline without crowding the name. No leading zero is ever
    stripped because none occurs — expiries are the last cadence-weekday of a
    month, always the 22nd-28th.
    """
    assert FMT._badge_expiry("2026-08-28") == "28Aug"
    assert FMT._badge_expiry("2026-09-25") == "25Sep"


@pytest.mark.parametrize("bad", [None, "", "not-a-date", "2026-13-99"])
def test_a_bad_expiry_degrades_instead_of_breaking_the_ticker(bad):
    """One malformed row must not take down the whole ticker."""
    assert FMT._badge_expiry(bad) in (bad or '—',)


# ============================================================================
# The tooltip
# ============================================================================
def _tooltips(section):
    found = []

    def walk(n):
        if isinstance(n, (list, tuple)):
            for item in n:
                walk(item)
            return
        if type(n).__name__ == 'Tooltip':
            found.append(n)
        children = getattr(n, 'children', None)
        if children is not None:
            walk(children)

    walk(section)
    return found


def test_the_tooltip_uses_pipes_hyphens_and_brackets(marquee):
    """
    ⚠ THE ONE TO KEEP for the tooltip. One scheme, no exceptions: pipes separate
    data points, a hyphen joins a label to its value, values sit in brackets.
    """
    text = _text(_tooltips(marquee([_alert()]))[0])

    assert '·' not in text, "no dots"
    assert '→' not in text, "no arrows"
    assert '|' in text and ' - (' in text


def test_the_tooltip_carries_the_LEVEL_and_not_the_price(marquee):
    """
    `22797.40 → CRIT 22,775.00` showed two numbers and made the reader work out
    which mattered. The critical level is the threshold that was reached; the
    price is where price happened to be.
    """
    text = _text(_tooltips(marquee([_alert()]))[0])

    assert '22,775.00' in text, "the critical level"
    assert '22797.40' not in text and '22,797.40' not in text, "not the price"


def test_the_tooltip_does_not_repeat_the_badge(marquee):
    """Name and expiry are on the badge; repeating them here was the duplication."""
    text = _text(_tooltips(marquee([_alert()]))[0])

    assert 'RELIANCE' not in text
    assert '25Aug' not in text


def test_the_tooltip_drops_side_and_strike(marquee):
    """Removed from this surface entirely — detail traded for legibility."""
    text = _text(_tooltips(marquee([_alert()]))[0])

    assert 'CALL' not in text
    assert '22,800' not in text


def test_the_tooltip_keeps_a_type_row(marquee):
    """
    Without it, entry and range entry are indistinguishable anywhere on this
    surface — they share a glyph by decision.
    """
    text = _text(_tooltips(marquee([_alert(alert_type=RANGE_ENTRY)]))[0])
    assert 'RANGE ENTRY' in text


def test_a_reversal_tooltip_omits_what_it_does_not_have(marquee):
    """
    A field with no value drops its whole pair rather than printing a blank, so a
    reversal renders short instead of padded with dashes.
    """
    text = _text(_tooltips(marquee([_reversal()]))[0])

    assert 'REVERSAL' in text
    assert 'Level' not in text
    assert 'Streak' not in text
    assert 'Wall' not in text


# ============================================================================
# The Recent Alerts card — same scheme, so one alert cannot read two ways
# ============================================================================
def test_the_recent_alerts_card_uses_the_same_punctuation(monkeypatch):
    # Patched on dashboard.panel — the card resolves its reader in ITS OWN module
    # globals, so patching app's re-exported copy would not reach it.
    from dashboard import panel as PN
    monkeypatch.setattr(PN, 'get_asset_recent_alerts', lambda *a, **k: [_alert()])

    text = _text(PN._create_recent_alerts_card('asset_1_NSE_EQ', '2026-08-25'))

    assert '·' not in text, "no dots here either"
    assert '→' not in text
    assert 'Level - (22,775.00)' in text
    assert '22797.40' not in text, "the card shows the level, not the price"


def test_both_dashboard_surfaces_share_one_naming(monkeypatch):
    """
    The marquee tooltip and the Recent Alerts card read `ALERT_DISPLAY`, so an
    alert type cannot be named differently depending on where it is shown.
    """
    from dashboard import panel as PN
    monkeypatch.setattr(PN, 'get_asset_recent_alerts',
                        lambda *a, **k: [_alert(alert_type=COMPLETION_PARTIAL)])

    text = _text(PN._create_recent_alerts_card('asset_1_NSE_EQ', '2026-08-25'))
    assert D.ALERT_DISPLAY[COMPLETION_PARTIAL] in text


# ============================================================================
# Telegram
# ============================================================================
@pytest.fixture
def telegram():
    gen = H.AlertGenerator.__new__(H.AlertGenerator)
    return gen._format_telegram


def _pre_body(msg):
    """The text inside the <pre> block, or None when there is no block."""
    if '<pre>' not in msg:
        return None
    return msg.split('<pre>', 1)[1].split('</pre>', 1)[0]


def test_the_two_display_maps_agree():
    """
    ⚠ THE ONE TO KEEP. `dashboard.ALERT_DISPLAY` and
    `hit_trigger_daemon.ALERT_DISPLAY` are two definitions of one naming — this
    one for the screen, that one for Telegram — and NOTHING else enforces their
    agreement. Change one without the other and the same alert reads differently
    depending on where it is seen.
    """
    assert D.ALERT_DISPLAY == H.ALERT_DISPLAY


@pytest.mark.parametrize("atype", ALL_TYPES)
def test_no_line_is_wide_enough_to_wrap(telegram, atype):
    """
    ⚠ The constraint that sank the previously rejected design: it assumed 30
    monospace columns and wrapped on a phone, destroying the alignment the block
    existed to provide. 22 is the working target — still unverified against the
    real client, but far below the figure that failed.
    """
    body = _pre_body(telegram(_alert(alert_type=atype)))
    if body is None:
        return                                   # a reversal carries no block
    for line in body.splitlines():
        assert len(line) <= 22, f"{atype}: {line!r} is {len(line)} columns"


@pytest.mark.parametrize("atype", ALL_TYPES)
def test_no_bold_survives_inside_the_block(telegram, atype):
    """
    Telegram ignores nested entities inside <pre>, so alignment and emphasis are
    mutually exclusive. Emphasis lives in the header only.
    """
    body = _pre_body(telegram(_alert(alert_type=atype)))
    if body is not None:
        assert '<b>' not in body


def test_the_message_says_direction_and_whether_it_is_an_exit(telegram):
    """
    ⚠ The point of the rewrite. `THESIS COMPLETED — FULLY` told the reader
    neither the direction nor whether to be getting in or out.
    """
    msg = telegram(_alert(alert_type=COMPLETION_FULL, conviction=2.1, label=SAFE))

    assert 'EXIT - COMPLETE' in msg
    assert 'Bullish move complete' in msg
    assert 'Reached safe wall' in msg


def test_a_bearish_move_says_bearish(telegram):
    """The direction word comes from `bias`, the single sign-only rule."""
    msg = telegram(_alert(alert_type=COMPLETION_PARTIAL, conviction=-3.0,
                          label=RISKY))

    assert 'Bearish move part done' in msg
    assert 'Reached risky wall' in msg


def test_telegram_carries_the_level_and_not_the_price(telegram):
    body = _pre_body(telegram(_alert()))

    # Two spaces: the label column is six wide, the width of "Streak".
    assert 'Level  - (22,775.00)' in body
    assert '22,797.40' not in body


def test_the_net_streak_is_its_own_row(telegram):
    """
    `conviction` is the net streak — the two sides' signed streaks averaged —
    and the row says so (2026-11-14; it was labelled `Conv`).
    """
    body = _pre_body(telegram(_alert(conviction=2.1)))

    assert any(line.startswith('Streak') for line in body.splitlines())


def test_a_range_entry_shows_its_zero_conviction(telegram):
    """
    `levels.classify` only returns range_entry when conviction is 0 or None, so
    the row can never carry information — it is shown anyway, by decision, so the
    message shape does not vary between types.
    """
    body = _pre_body(telegram(_alert(alert_type=RANGE_ENTRY, conviction=0.0,
                                     label=SAFE)))

    assert 'Range entry - safe' in body
    assert 'Streak - (+0.0)' in body


def test_a_reversal_is_plain_text_with_no_block(telegram):
    """
    No wall, no level, no conviction. Two prose lines need no alignment, and a
    code block around them would be chrome around nothing.
    """
    msg = telegram(_reversal(side='call'))

    assert '<pre>' not in msg
    assert 'REVERSAL' in msg
    assert 'Call view reversed' in msg
    assert '0' not in msg.split('\n\n', 1)[1], "never fabricate a strike or level"
