"""
The close-of-day run happens ONCE per trading day, and a restart cannot repeat it.

services/engine.py::close_of_day_due / run_close_of_day, and eod/eod.py's marker
(CLOSE_OF_DAY_MARKER, close_of_day_claimed, claim_close_of_day).

⚠ THE DEFECT THIS EXISTS FOR (2026-11-16). The engine's memory of "today's run
happened" was a local variable inside main(), reset on every process start. The
trigger had just become `window_closed_today()` — true at any moment after 15:30 —
so a restart after the close found the window closed, remembered no run, and ran
the 84-asset post-close cycle and every EOD step again. It happened at 17:18 that
day, after a rebuild, two hours after the real run. The rule, in the user's words:
the sequence runs ONLY as the one EOD run after that day's close — never on a
restart, never twice.

The memory is now a file under data/, written when the run is CLAIMED, before the
first request. `test_a_restart_after_the_close_does_NOT_run_again` is the one to
keep: nothing in memory links its two evaluations — the file is the only state.

Every path is under tmp_path; the schedule config is a throwaway, never the repo's;
no database is opened; no clock is patched (`now` is injected).

Run:  venv/bin/python -m pytest tests/test_close_of_day_once.py -q
"""
import fnmatch
import json
import logging
import os
import sys
from datetime import datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eod import eod                                               # noqa: E402
from market import scheduler                                      # noqa: E402
from services import engine as E                                  # noqa: E402
from services.engine import close_of_day_due, run_close_of_day    # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Every date fixture asserts its own weekday before use — the discipline of
# tests/test_scheduler.py and tests/test_temporal.py.
TUESDAY = datetime(2026, 8, 11, 11, 0)             # mid-session
JUST_AFTER_CLOSE = datetime(2026, 8, 11, 15, 30, 1)
LATE_EVENING = datetime(2026, 8, 11, 23, 0)        # a restart hours after the close
WEDNESDAY = datetime(2026, 8, 12, 16, 0)           # the next trading day, after its close
SATURDAY_EVENING = datetime(2026, 8, 15, 16, 0)


def test_the_date_fixtures_are_the_weekdays_they_claim():
    assert TUESDAY.weekday() == 1
    assert JUST_AFTER_CLOSE.date() == LATE_EVENING.date() == TUESDAY.date()
    assert WEDNESDAY.weekday() == 2
    assert SATURDAY_EVENING.weekday() == 5


# ============================================================================
# Fixtures
# ============================================================================
def _manager(tmp_path, holidays=frozenset()):
    """A ScheduleManager over a throwaway config. Holidays passed as data, default none."""
    cfg = tmp_path / "schedule_config.json"
    cfg.write_text(json.dumps({"enabled": True, "schedule_type": "weekdays",
                               "schedule_date": None,
                               "start_time": "09:15", "end_time": "15:30"}))
    return scheduler.ScheduleManager(str(cfg), holidays=holidays)


@pytest.fixture
def marker(tmp_path):
    return str(tmp_path / "eod_last_run.txt")


class _Recorder:
    """Stands in for collect_full_cycle / run_eod_tasks and records every call."""

    def __init__(self):
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return (0, 0)


# ============================================================================
# ⚠ Once per day, whatever restarts
# ============================================================================
def test_a_restart_after_the_close_does_NOT_run_again(tmp_path, marker):
    """
    ⚠ THE ONE TO KEEP. The first evaluation after the close is due; once the day
    is claimed, a FRESH manager and a fresh evaluation hours later — nothing in
    memory shared between the two — answer not due. Deleting the file makes it
    due again, which proves the file is what blocks, not something else.
    """
    assert close_of_day_due(_manager(tmp_path), now=JUST_AFTER_CLOSE, marker_path=marker) is True

    assert eod.claim_close_of_day(JUST_AFTER_CLOSE.date(), marker) is True

    fresh = _manager(tmp_path)                       # "a new process"
    assert close_of_day_due(fresh, now=LATE_EVENING, marker_path=marker) is False
    assert close_of_day_due(fresh, now=JUST_AFTER_CLOSE, marker_path=marker) is False

    os.remove(marker)
    assert close_of_day_due(fresh, now=LATE_EVENING, marker_path=marker) is True


def test_the_first_evaluation_after_the_close_is_due(tmp_path, marker):
    """
    No marker: due one second after the close AND hours later. Option 1 as the
    user chose it — a day never claimed still runs once, however late the engine
    comes up; a start window after the close was declined.
    """
    mgr = _manager(tmp_path)
    assert close_of_day_due(mgr, now=JUST_AFTER_CLOSE, marker_path=marker) is True
    assert close_of_day_due(mgr, now=LATE_EVENING, marker_path=marker) is True


def test_nothing_is_due_before_the_close_or_on_a_non_scheduled_day(tmp_path, marker):
    """Marker or no marker, the window question still has to be answered first."""
    mgr = _manager(tmp_path)
    assert close_of_day_due(mgr, now=TUESDAY, marker_path=marker) is False
    assert close_of_day_due(mgr, now=SATURDAY_EVENING, marker_path=marker) is False
    holiday = _manager(tmp_path, holidays=frozenset({JUST_AFTER_CLOSE.date()}))
    assert close_of_day_due(holiday, now=JUST_AFTER_CLOSE, marker_path=marker) is False


def test_yesterdays_claim_does_not_block_today(tmp_path, marker):
    assert eod.claim_close_of_day(TUESDAY.date(), marker) is True
    assert close_of_day_due(_manager(tmp_path), now=WEDNESDAY, marker_path=marker) is True


# ============================================================================
# The marker itself
# ============================================================================
def test_the_claim_is_a_file_holding_todays_date(marker):
    assert eod.close_of_day_claimed(TUESDAY.date(), marker) is False   # no file yet
    assert eod.claim_close_of_day(TUESDAY.date(), marker) is True
    with open(marker, encoding='utf-8') as f:
        assert f.read().strip() == "2026-08-11"
    assert eod.close_of_day_claimed(TUESDAY.date(), marker) is True
    assert eod.close_of_day_claimed(WEDNESDAY.date(), marker) is False


def test_the_claim_is_written_BEFORE_the_cycle_starts(marker, monkeypatch):
    """claim -> cycle -> EOD, in that order, for the same day."""
    order = []

    def cycle(engine, assets):
        assert eod.close_of_day_claimed(TUESDAY.date(), marker) is True, \
            "the cycle started before the day was claimed on disk"
        order.append('cycle')
        return (len(assets), 0)

    def eod_tasks(target_date=None):
        order.append(('eod', target_date))

    monkeypatch.setattr(E, 'collect_full_cycle', cycle)
    monkeypatch.setattr(eod, 'run_eod_tasks', eod_tasks)
    monkeypatch.setattr(E, 'running', True)

    assert run_close_of_day(object(), ['a', 'b'], TUESDAY.date(), marker_path=marker) is True
    assert order == ['cycle', ('eod', TUESDAY.date())]


def test_an_interrupted_run_is_not_retried_that_day(tmp_path, marker, monkeypatch, caplog):
    """
    SIGTERM during the cycle clears `running`. The EOD tasks then do not run, the
    day stays claimed, and a later evaluation is NOT due — the user's decision: a
    half-finished day is not re-run.
    """
    eod_tasks = _Recorder()

    def cycle(engine, assets):
        monkeypatch.setattr(E, 'running', False)     # what signal_handler does
        return (1, 0)

    monkeypatch.setattr(E, 'collect_full_cycle', cycle)
    monkeypatch.setattr(eod, 'run_eod_tasks', eod_tasks)
    monkeypatch.setattr(E, 'running', True)

    with caplog.at_level(logging.WARNING):
        assert run_close_of_day(object(), ['a'], TUESDAY.date(), marker_path=marker) is True

    assert eod_tasks.calls == []
    assert eod.close_of_day_claimed(TUESDAY.date(), marker) is True
    assert close_of_day_due(_manager(tmp_path), now=LATE_EVENING, marker_path=marker) is False
    assert any("will NOT be retried today" in r.getMessage() for r in caplog.records)


def test_a_claim_that_cannot_be_written_refuses_to_run(tmp_path, monkeypatch, caplog):
    """No claim, no run: a run whose claim did not stick could be repeated after a restart."""
    unwritable = str(tmp_path / "no_such_dir" / "eod_last_run.txt")
    cycle = _Recorder()
    monkeypatch.setattr(E, 'collect_full_cycle', cycle)
    monkeypatch.setattr(E, 'running', True)

    with caplog.at_level(logging.ERROR):
        assert eod.claim_close_of_day(TUESDAY.date(), unwritable) is False
        assert run_close_of_day(object(), ['a'], TUESDAY.date(), marker_path=unwritable) is False

    assert cycle.calls == []
    assert any("NOT started" in r.getMessage() for r in caplog.records)


def test_an_unreadable_marker_counts_as_claimed(tmp_path, caplog):
    """A marker that exists but cannot be read is an unknown state, and unknown means do not run."""
    as_directory = tmp_path / "eod_last_run.txt"
    as_directory.mkdir()
    with caplog.at_level(logging.ERROR):
        assert eod.close_of_day_claimed(TUESDAY.date(), str(as_directory)) is True
    assert close_of_day_due(_manager(tmp_path), now=JUST_AFTER_CLOSE,
                            marker_path=str(as_directory)) is False
    assert any("cannot be read" in r.getMessage() for r in caplog.records)


# ============================================================================
# Source-level pins
# ============================================================================
def test_the_process_variable_is_gone():
    """
    `_eod_run_today` was the defect: process memory, reset on every start. A
    re-added copy would run perfectly and be wrong only on a restart after the
    close, which no behavioural test here can see.
    """
    with open(os.path.join(REPO_ROOT, 'services', 'engine.py'), encoding='utf-8') as f:
        assert '_eod_run_today' not in f.read()


def test_the_marker_is_not_something_the_monthly_reset_deletes():
    """
    nuke.command / nuke.bat delete data/options_database.db* and the logs. The
    marker must survive a reset: a reset in the evening of a trading day followed
    by a restart must not re-run that day's close-of-day.
    """
    name = os.path.basename(eod.CLOSE_OF_DAY_MARKER)
    assert os.path.dirname(eod.CLOSE_OF_DAY_MARKER) == 'data'
    assert not fnmatch.fnmatch(name, 'options_database.db*')
    assert not name.endswith('.db')
    for script in ('nuke.command', 'nuke.bat'):
        with open(os.path.join(REPO_ROOT, script), encoding='utf-8') as f:
            for line in f:
                stripped = line.strip()
                if stripped.startswith(('#', 'REM', 'rem', '::')):
                    continue
                assert name not in line, f"{script} touches the marker: {stripped}"
