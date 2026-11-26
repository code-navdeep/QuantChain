"""
`ScheduleManager` — should a service be working right now?

The defect this pins, fixed 2026-08-15: `is_within_collection_window()` opened
with its own `enabled` check, so it returned `False` for two OPPOSITE
instructions — "outside the window" (sleep) and "scheduling is off" (run
continuously, forever). Five callers each disambiguated by hand:

    if config['enabled'] and not mgr.is_within_collection_window():

That was correct. Nothing marked the first half as load-bearing, and it reads as
a redundant check against a method already testing the same flag — so deleting
it was the obvious cleanup, and it made that service sleep FOREVER whenever
scheduling was disabled. `hit_trigger_daemon`'s gate has no log line, so there it
would have been silent: no alerts, container healthy, dashboard rendering fine.

Three properties, none of which any other test touches:

  * `should_run_now()` composes the two, and is the only question a loop asks.
  * `is_within_collection_window()` no longer consults `enabled` — the structural
    half. With the flag off and the clock inside the window it must now answer
    True, where the old code answered False. That single case is what separates
    the fixed module from the broken one.
  * **No caller re-derives the composition.** Source-level, because a re-added
    `config['enabled'] and` works perfectly and silently.

A fourth, since 2026-11-16: `window_closed_today()` — the END-OF-DAY question the
engine asks to run its post-close full cycle and the EOD tasks. True on a
scheduled day once `end_time` has passed; ignores `enabled` as the window
question does; False on a non-scheduled day and for an overnight window.

No database, no network, no production config: every manager is built from a
temp `schedule_config.json`, and `datetime.now()` is frozen per test so nothing
here depends on the day it is run.

Run:  venv/bin/python -m pytest tests/test_scheduler.py -q
"""
import json
import os
import sys
from datetime import datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from market import scheduler  # noqa: E402


# Every date fixture asserts its own weekday before it is used — a fixture that
# drifted onto the wrong day would otherwise pass while testing nothing. Same
# discipline as tests/test_temporal.py and tests/test_expiry_cache.py.
TUESDAY = datetime(2026, 8, 11, 11, 0)      # weekday, mid-session
SATURDAY = datetime(2026, 8, 15, 11, 0)     # weekend, same clock time


def test_the_date_fixtures_are_the_weekdays_they_claim():
    assert TUESDAY.weekday() == 1, "TUESDAY is not a Tuesday"
    assert SATURDAY.weekday() == 5, "SATURDAY is not a Saturday"


# ============================================================================
# Fixtures
# ============================================================================
def _manager(tmp_path, *, enabled=True, start="09:15", end="15:30",
             schedule_type="weekdays", schedule_date=None, holidays=frozenset()):
    """
    A ScheduleManager over a throwaway config — never the repo's own.

    ⚠ HOLIDAYS ARE PASSED AS DATA, DEFAULTING TO NONE. ScheduleManager loads
    `data/holidays.txt` when not given a set, so without this every assertion
    below would silently depend on the real calendar not containing a fixture
    date — and would break the year someone adds one. Same discipline
    test_temporal.py follows for the same reason.
    """
    cfg = tmp_path / "schedule_config.json"
    cfg.write_text(json.dumps({
        "enabled": enabled,
        "schedule_type": schedule_type,
        "schedule_date": schedule_date,
        "start_time": start,
        "end_time": end,
    }))
    return scheduler.ScheduleManager(str(cfg), holidays=holidays)


def _freeze(monkeypatch, when):
    """Pin scheduler's clock. Subclasses the real datetime so strptime survives."""
    real = scheduler.datetime

    class _Frozen(real):
        @classmethod
        def now(cls, tz=None):
            return when

    monkeypatch.setattr(scheduler, 'datetime', _Frozen)


# ============================================================================
# The truth table
# ============================================================================
@pytest.mark.parametrize("enabled, when, expected, why", [
    (True,  TUESDAY,  True,  "weekday, inside the window"),
    (True,  datetime(2026, 8, 11, 16, 30), False, "weekday, after the close"),
    (True,  datetime(2026, 8, 11, 8, 0),   False, "weekday, before the open"),
    (True,  SATURDAY, False, "inside the clock window, but a weekend"),
    (False, TUESDAY,  True,  "scheduling off -> run continuously"),
    (False, SATURDAY, True,  "scheduling off -> run even on a weekend"),
])
def test_should_run_now(tmp_path, monkeypatch, enabled, when, expected, why):
    _freeze(monkeypatch, when)
    assert _manager(tmp_path, enabled=enabled).should_run_now() is expected, why


# ============================================================================
# ⚠ The structural half — the window question no longer reads the flag
# ============================================================================
def test_is_within_collection_window_ignores_enabled(tmp_path, monkeypatch):
    """
    ⚠ THE ONE TO KEEP. This single assertion is the whole fix.

    Flag OFF, clock INSIDE the window. The old method short-circuited on
    `enabled` and answered False; it must now answer True, because it is being
    asked about the WINDOW and the window is open.

    While it answered False here, `False` meant "sleep" and "run forever" at the
    same time, and every caller had to carry a second check to tell them apart.
    """
    _freeze(monkeypatch, TUESDAY)
    mgr = _manager(tmp_path, enabled=False)

    assert mgr.is_within_collection_window() is True
    assert mgr.should_run_now() is True          # and the composition still says run


def test_the_two_methods_disagree_only_when_scheduling_is_off(tmp_path, monkeypatch):
    """With the flag on they are the same question, and must give one answer."""
    _freeze(monkeypatch, TUESDAY)
    mgr = _manager(tmp_path, enabled=True)
    assert mgr.should_run_now() is mgr.is_within_collection_window()

    _freeze(monkeypatch, SATURDAY)
    assert mgr.should_run_now() is mgr.is_within_collection_window()


# ============================================================================
# ⚠ The counterfactual — reimplement the deleted rule and watch it diverge
# ============================================================================
def _old_is_within_collection_window(mgr):
    """The pre-fix body, verbatim: the `enabled` check that has been removed."""
    if not mgr.schedule_config['enabled']:
        return False
    return mgr.is_within_collection_window()


def test_the_naive_cleanup_slept_forever(tmp_path, monkeypatch):
    """
    ⚠ Without this, every test above passes against the broken module too — the
    old COMPOSED form was correct, so only the broken *cleanup* discriminates.

    This is what a maintainer would have written on deciding that
    `config['enabled'] and` was redundant. Under the old method it sleeps with
    the market open and scheduling disabled; under `should_run_now` there is no
    longer a half to drop.
    """
    _freeze(monkeypatch, TUESDAY)
    mgr = _manager(tmp_path, enabled=False)

    naive_gate_sleeps = not _old_is_within_collection_window(mgr)
    assert naive_gate_sleeps is True, "the old trap is not being reproduced"

    assert (not mgr.should_run_now()) is False, "the fixed form must never sleep here"


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("when", [TUESDAY, SATURDAY,
                                  datetime(2026, 8, 11, 16, 30)])
def test_the_fix_changed_no_BEHAVIOUR(tmp_path, monkeypatch, enabled, when):
    """
    The old five-part predicate, written out correctly, agrees with
    `should_run_now` everywhere. The fix removed a hazard, not a behaviour — and
    saying so is what makes the counterfactual above meaningful.
    """
    _freeze(monkeypatch, when)
    mgr = _manager(tmp_path, enabled=enabled)

    old_gate_sleeps = (mgr.schedule_config['enabled']
                       and not _old_is_within_collection_window(mgr))
    assert old_gate_sleeps == (not mgr.should_run_now())


# ============================================================================
# ⚠ No caller may re-derive the composition
# ============================================================================
# The dashboard's entry is dashboard/callbacks.py, not app.py: its only
# consultation of the schedule is update_health_indicator's OFF-HOURS dot, which
# moved there with the other 23 callbacks on 2026-08-29.
_CALLERS = ['services/engine.py', 'services/ohlc_engine.py',
            'services/hit_trigger_daemon.py', 'dashboard/callbacks.py']
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.mark.parametrize("filename", _CALLERS)
def test_no_caller_decides_on_enabled(filename):
    """
    ⚠ Source-level on purpose: a re-added `config['enabled'] and …` runs
    perfectly and is wrong only in the one state nobody tests by hand.

    Reading the flag to REPORT it — the startup log lines — is fine and stays.
    This forbids reading it to DECIDE.
    """
    text = open(os.path.join(_ROOT, filename)).read()

    for marker in ("enabled'] and", 'enabled"] and', ".get('enabled')"):
        assert marker not in text, (
            f"{filename} composes the schedule predicate itself ({marker!r}); "
            f"call scheduler.should_run_now() instead")


@pytest.mark.parametrize("filename", _CALLERS)
def test_every_caller_gates_on_should_run_now(filename):
    """The converse: the rule above is satisfiable by deleting the gate entirely."""
    text = open(os.path.join(_ROOT, filename)).read()
    assert 'should_run_now()' in text, f"{filename} no longer consults the schedule"


# ============================================================================
# ⚠ Market holidays
# ============================================================================
HOLIDAY = datetime(2026, 8, 11, 11, 0)          # the TUESDAY above, made a holiday
BEFORE = datetime(2026, 8, 10, 11, 0)           # Monday
AFTER = datetime(2026, 8, 12, 11, 0)            # Wednesday


def test_the_holiday_fixtures_are_the_weekdays_they_claim():
    assert BEFORE.weekday() == 0 and AFTER.weekday() == 2


def test_a_holiday_is_not_a_working_day(tmp_path, monkeypatch):
    """
    ⚠ THE ONE TO KEEP. A holiday was an ordinary Tuesday to the whole system
    until 2026-08-27: starting the app on one had every service fetch from a
    CLOSED exchange, get nothing back, and drive all four health dots red while
    behaving perfectly correctly.
    """
    _freeze(monkeypatch, HOLIDAY)
    mgr = _manager(tmp_path, holidays=frozenset({HOLIDAY.date()}))

    assert mgr.should_run_now() is False
    assert mgr.is_within_collection_window() is False


def test_the_days_either_side_of_it_still_work(tmp_path, monkeypatch):
    """The converse — otherwise "never run" would satisfy the rule above."""
    holidays = frozenset({HOLIDAY.date()})

    for when in (BEFORE, AFTER):
        _freeze(monkeypatch, when)
        assert _manager(tmp_path, holidays=holidays).should_run_now() is True


def test_daily_is_blocked_by_a_holiday_too(tmp_path, monkeypatch):
    """`daily` means every day INCLUDING weekends — but not a closed market."""
    _freeze(monkeypatch, HOLIDAY)
    mgr = _manager(tmp_path, schedule_type='daily',
                   holidays=frozenset({HOLIDAY.date()}))
    assert mgr.should_run_now() is False

    _freeze(monkeypatch, SATURDAY)                 # daily covers weekends
    assert _manager(tmp_path, schedule_type='daily').should_run_now() is True


def test_ONCE_is_NOT_blocked_by_a_holiday(tmp_path, monkeypatch):
    """
    ⚠ THE DELIBERATE EXCEPTION, and the one a future tidy-up would break.

    `once` names a specific date the operator chose. Folding all three branches
    together — the obvious simplification — would silently override that choice.
    """
    _freeze(monkeypatch, HOLIDAY)
    mgr = _manager(tmp_path, schedule_type='once',
                   schedule_date=HOLIDAY.date().isoformat(),
                   holidays=frozenset({HOLIDAY.date()}))

    assert mgr.should_run_now() is True


def test_once_without_a_date_never_runs(tmp_path, monkeypatch):
    _freeze(monkeypatch, TUESDAY)
    assert _manager(tmp_path, schedule_type='once',
                    schedule_date=None).should_run_now() is False


def test_an_unknown_schedule_type_disables_everything(tmp_path, monkeypatch):
    """
    ⚠ A TYPO SLEEPS FOREVER. `"weekday"` for `"weekdays"` makes no day a
    scheduled day, so every gated service sleeps with the market open. The engine
    and price feed log it once a minute; hit_trigger_daemon's gate has no log
    line at all, so there it is completely silent — no alerts, containers
    healthy, dashboard rendering normally.
    """
    _freeze(monkeypatch, TUESDAY)
    assert _manager(tmp_path, schedule_type='weekday').should_run_now() is False


# ============================================================================
# ⚠ The probes ask, they do not decide
# ============================================================================
_PROBES = ['check_engine.py', 'check_ohlc_engine.py',
           'check_oi_daemon.py', 'check_hit_daemon.py']


@pytest.mark.parametrize("filename", _PROBES)
def test_no_probe_holds_its_own_market_hours(filename):
    """
    ⚠ Source-level: a re-added window runs perfectly and is wrong only on the
    days nobody checks by hand — holidays, and the minute around the close.

    All four carried a byte-identical copy of the predicate until 2026-08-27,
    one minute wider than utils' session gate and blind to holidays.
    """
    path = os.path.join(_ROOT, 'healthchecks', filename)
    text = open(path).read()

    assert 'should_be_working()' in text, \
        f"{filename} no longer consults the shared schedule"
    for marker in ('9 * 60 + 15', 'weekday() < 5'):
        assert marker not in text, (
            f"{filename} has regrown its own market-hours window ({marker!r}); "
            f"ask _probe.should_be_working() so a probe and its service agree")


# ============================================================================
# ⚠ window_closed_today — the end-of-day question (2026-11-16)
# ============================================================================
CLOSE = datetime(2026, 8, 11, 15, 30)                # the TUESDAY, at end_time exactly
JUST_AFTER_CLOSE = datetime(2026, 8, 11, 15, 30, 1)
JUST_BEFORE_CLOSE = datetime(2026, 8, 11, 15, 29, 59)
LATE_EVENING = datetime(2026, 8, 11, 23, 0)


@pytest.mark.parametrize("when, expected, why", [
    (JUST_AFTER_CLOSE,  True,  "one second past the close"),
    (LATE_EVENING,      True,  "a restart hours after the close must still see it closed"),
    (CLOSE,             False, "end_time itself is still INSIDE the window — should_run_now is True there"),
    (JUST_BEFORE_CLOSE, False, "still open"),
    (TUESDAY,           False, "mid-session"),
    (datetime(2026, 8, 11, 8, 0), False, "before the open: today's window has not closed, it has not opened"),
])
def test_window_closed_today(tmp_path, when, expected, why):
    """
    The engine used to fire its EOD work on a loop iteration whose clock read
    15:30–15:59. A 22-minute post-close cycle started at 15:31 would have pushed
    it past the hour and lost the day; a restart after 16:00 never ran it. The
    scheduler's answer has neither hole: LATE_EVENING is the one to keep.
    """
    assert _manager(tmp_path).window_closed_today(now=when) is expected, why


def test_window_closed_today_is_the_complement_of_the_window_on_a_scheduled_day(tmp_path):
    """On a scheduled day, after the open, exactly one of the two is True."""
    mgr = _manager(tmp_path)
    for when in (TUESDAY, CLOSE, JUST_BEFORE_CLOSE, JUST_AFTER_CLOSE, LATE_EVENING):
        inside = mgr._start_time <= when.time() <= mgr._end_time
        assert mgr.window_closed_today(now=when) is (not inside), when


def test_window_closed_today_on_a_non_scheduled_day_is_False(tmp_path):
    """A Saturday and a holiday have no window to close — no post-close cycle, no EOD run."""
    saturday_evening = datetime(2026, 8, 15, 16, 0)
    assert saturday_evening.weekday() == 5
    assert _manager(tmp_path).window_closed_today(now=saturday_evening) is False

    holiday_evening = datetime(2026, 8, 11, 16, 0)
    mgr = _manager(tmp_path, holidays=frozenset({holiday_evening.date()}))
    assert mgr.window_closed_today(now=holiday_evening) is False


def test_window_closed_today_ignores_enabled(tmp_path):
    """
    Like is_within_collection_window: with scheduling OFF the engine never sleeps,
    and still has to know when the trading day it collected for has ended.
    """
    assert _manager(tmp_path, enabled=False).window_closed_today(now=JUST_AFTER_CLOSE) is True
    assert _manager(tmp_path, enabled=False).window_closed_today(now=TUESDAY) is False


def test_window_closed_today_is_False_for_an_overnight_window(tmp_path):
    """start > end wraps past midnight; its close belongs to the next calendar day."""
    mgr = _manager(tmp_path, start="20:00", end="04:00")
    assert mgr.window_closed_today(now=datetime(2026, 8, 11, 5, 0)) is False
    assert mgr.window_closed_today(now=datetime(2026, 8, 11, 23, 0)) is False


def test_window_closed_today_reads_the_clock_when_not_given_one(tmp_path, monkeypatch):
    """Production passes nothing: the method reads datetime.now()."""
    _freeze(monkeypatch, JUST_AFTER_CLOSE)
    assert _manager(tmp_path).window_closed_today() is True
    _freeze(monkeypatch, TUESDAY)
    assert _manager(tmp_path).window_closed_today() is False
