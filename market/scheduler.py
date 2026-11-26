"""
Shared schedule manager for engine.py, ohlc_engine.py, and hit_trigger_daemon.py.

All three read the same schedule_config.json so the OI collection, OHLC
publishing, and hit-trigger alerting windows stay in lockstep.
"""

import os
import json
import logging
from datetime import datetime

from market import market_calendar

logger = logging.getLogger(__name__)


class ScheduleManager:
    """Manages scheduling logic for continuous collection"""

    def __init__(self, config_file_path: str = "schedule_config.json",
                 holidays: frozenset = None):
        self.config_file = config_file_path
        self.schedule_config = self.load_schedule_config()
        self._start_time = self._parse_time(self.schedule_config['start_time'])
        self._end_time = self._parse_time(self.schedule_config['end_time'])
        # Loaded ONCE, like the config itself — the schedule is read at
        # startup and a change needs a restart. The app is
        # started by hand each morning, so a holidays.txt edit applies from the
        # next start, which is the same contract.
        #
        # Injectable so tests can pass a known set instead of reading the repo's
        # real calendar — the discipline test_temporal.py already follows.
        self._holidays = (market_calendar.load_holidays()
                          if holidays is None else holidays)

    def load_schedule_config(self) -> dict:
        """Load schedule configuration from JSON file"""
        if not os.path.exists(self.config_file):
            raise FileNotFoundError(f"Schedule config file not found: {self.config_file}")

        with open(self.config_file, 'r') as f:
            return json.load(f)

    def should_run_now(self) -> bool:
        """Should a service be working right now? THE question a loop asks.

        Two states collapse into one answer here, and they are opposites:

            enabled = false   ->  True, always. Scheduling is off, so the
                                  service runs continuously.
            enabled = true    ->  whether NOW is inside the window.

        ⚠ THIS EXISTS BECAUSE THE COMPOSITION USED TO LIVE AT EVERY CALL SITE.
        `is_within_collection_window` opened with the same `enabled` check, so it
        returned False both for "outside the window" (sleep) and for "scheduling
        is off" (run forever). Five callers each disambiguated by hand:

            if config['enabled'] and not mgr.is_within_collection_window():

        That was correct, and nothing marked the first half as load-bearing — it
        reads as a redundant check against a method already testing the flag.
        Deleting it, the obvious cleanup, made a service sleep FOREVER whenever
        scheduling was disabled, logging "outside collection window" once a
        minute with the market open. For hit_trigger_daemon that is no alerting
        at all, with the container healthy and the dashboard fine.

        So: no caller reads `schedule_config['enabled']` to decide anything.
        Reading it to *report* it — the startup log lines — is fine.
        """
        if not self.schedule_config['enabled']:
            return True
        return self.is_within_collection_window()

    def is_within_collection_window(self) -> bool:
        """Is NOW inside the configured window? The window question ALONE.

        Deliberately does NOT consult `enabled` — that is `should_run_now`'s job,
        and conflating the two here is the defect described above. A loop wants
        `should_run_now`; this answers the narrower question for anything that
        genuinely needs it.
        """
        now = datetime.now()

        # Check if we're in the right day
        if not self._is_scheduled_day(now):
            return False

        # Check if we're within time window
        current_time = now.time()

        if self._start_time <= self._end_time:
            return self._start_time <= current_time <= self._end_time
        else:
            return current_time >= self._start_time or current_time <= self._end_time

    def window_closed_today(self, now=None) -> bool:
        """Has today's collection window CLOSED? The end-of-day question (2026-11-16).

        True when today is a scheduled day and the clock has passed `end_time`.
        The engine asks it as ONE of its two conditions for the close-of-day run
        (the post-close full cycle, then the end-of-day tasks). This answers the
        WINDOW question only. The ONCE-A-DAY question is answered by the on-disk
        marker `eod.CLOSE_OF_DAY_MARKER` (`engine.close_of_day_due` composes the
        two), so a restart after the close finds the day already claimed and does
        NOT run it again. It replaced a loop-bottom check of `now.hour == 15 and
        now.minute >= 30`, which fired only on an iteration whose clock read
        15:30–15:59 — so a long post-close task could push it past 16:00 and lose
        the day.

        Like `is_within_collection_window`, this deliberately does NOT consult
        `enabled`: with scheduling off the engine never sleeps, and still has to
        know when the trading day it is collecting for has ended. The window
        question and the enabled flag stay separate for the reason documented on
        `should_run_now`.

        An OVERNIGHT window (`start > end`, wrapping past midnight) has no "closed
        today" — its close belongs to the next calendar day — so this answers
        False for one. Nothing in the system configures such a window.

        `now` is injectable for tests; production passes nothing.
        """
        now = datetime.now() if now is None else now
        if self._start_time > self._end_time:
            return False
        if not self._is_scheduled_day(now):
            return False
        return now.time() > self._end_time

    def _is_scheduled_day(self, check_datetime) -> bool:
        """
        Does this date fall on a scheduled day?

        `schedule_type` takes three values, and each answers a different question:

            once      only the exact `schedule_date` (YYYY-MM-DD). NEVER runs if
                      that field is null.
            daily     every day, weekends included.
            weekdays  Mon-Fri. This is what the system is configured with.

        ⚠ HOLIDAYS BLOCK `weekdays` AND `daily`, BUT NOT `once`. Both of the
        first two mean "normal trading days", and a market holiday is not one —
        before 2026-08-27 a holiday looked like an ordinary Tuesday, so starting
        the app on one had every service fetch from a closed exchange, get
        nothing back, and drive all four health dots red while behaving
        correctly. `once` names a specific date the operator chose deliberately,
        and overriding that silently is not this function's business.

        ⚠ AN UNKNOWN schedule_type RETURNS False, WHICH DISABLES EVERYTHING.
        Misspell it — `"weekday"` for `"weekdays"` — and no day is ever a
        scheduled day, so every gated service sleeps for ever. The engine and
        price feed log "Outside collection window" once a minute;
        hit_trigger_daemon's gate has no log line at all, so there it is silent:
        no alerts, containers healthy, dashboard rendering normally.
        """
        schedule_type = self.schedule_config['schedule_type']

        if schedule_type == 'once':
            if not self.schedule_config['schedule_date']:
                return False
            schedule_date = datetime.strptime(self.schedule_config['schedule_date'], '%Y-%m-%d').date()
            return check_datetime.date() == schedule_date

        day = check_datetime.date()

        if schedule_type == 'weekdays':
            # "Weekday AND not a holiday" IS a trading day — market_calendar owns
            # that definition, so it is not restated here.
            return market_calendar.is_trading_day(day, self._holidays)

        if schedule_type == 'daily':
            # Deliberately not is_trading_day: `daily` means weekends too. Only
            # the holiday half applies.
            return day not in self._holidays

        return False

    def _parse_time(self, time_str: str):
        """Parse time string in HH:MM format"""
        try:
            return datetime.strptime(time_str, '%H:%M').time()
        except ValueError:
            logger.error(f"Invalid time format: {time_str}")
            return datetime.strptime('09:15', '%H:%M').time()
