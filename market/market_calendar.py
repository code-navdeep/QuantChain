"""
The market calendar — which days are trading days.

⚠ WHY THIS IS ITS OWN MODULE, AND NOT BESIDE THE PANDAS-CARRYING ONES.

`load_holidays` used to live alongside the strike-position and time-block code,
which imports **pandas** at module scope — today that is `market/strikes.py` and
`market/timeblocks.py`. Two things need holiday knowledge and cannot afford it:

  * `scheduler.py`, which the four healthcheck probes now consult. Those probes
    are kept **independent of the app on purpose**, so a liveness probe still
    works when the app is broken; importing `db` would couple the probe to the
    thing it probes. Measured: a stdlib probe imports in ~29 ms and 14 MB;
    pulling in a pandas-carrying module costs ~359 ms and 67 MB.
  * The services themselves, which is the smaller point but the same one.

The real requirement is not "stdlib" for its own sake. It is that **a probe may
depend only on things whose failure means the same thing the probe is
reporting.** A probe that dies because an unrelated module would not import tells
you nothing about the service it watches — and its value is highest exactly when
the app is broken, which is when coupling costs most.

So the parser moves here rather than being copied. One definition, reachable
from both sides.

⚠ A NEW PACKAGE DIRECTORY MUST BE ADDED TO THE DOCKERFILE'S COPY LIST. A module
added inside `market/` needs nothing — `COPY market/ market/` takes the whole
directory. A module left out of the image put the engine in a restart loop with
no collection at all on 2026-08-06;
`tests/test_construction.py::test_every_package_is_copied_into_the_image`
enforces it.

Stdlib only. Nothing here may grow an import that is not.
"""

import logging
import os
from datetime import date, datetime

logger = logging.getLogger(__name__)

# ⚠ RELATIVE TO THE WORKING DIRECTORY, NEVER TO `__file__`.
#
# This was `os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data',
# 'holidays.txt')`, which was correct only while this module sat at the project
# root. Moving it into `market/` on 2026-08-28 pointed it at
# `<root>/market/data/holidays.txt` — a directory that does not exist — and
# `load_holidays` WARNS rather than raising, so it returned an empty frozenset
# and every trading-day count in the system silently counted holidays as
# working days: days to expiry, days since shift, the CM-25 expiry bracket, and
# the scheduler's holiday blocking. Nothing failed. 770 tests stayed green, because
# `test_temporal.py` deliberately passes an EMPTY holiday set so its assertions
# cannot break when holidays.txt is updated for a new year.
#
# The plain form is what every database path in the system already uses, and it
# is correct in both places this runs: the containers set `WORKDIR /app` with
# `./data` bind-mounted there, and the suite runs from the repository root.
HOLIDAYS_PATH = os.path.join('data', 'holidays.txt')


def load_holidays(path: str = HOLIDAYS_PATH) -> frozenset:
    """
    Parse `data/holidays.txt` into a frozenset of `date` objects.

    Format: one `dd/mm/yyyy` per line; `#` starts a comment; blank lines ignored.

    A missing file is NOT fatal — it degrades to weekends-only and warns, because
    an absent holiday calendar should not take down collection. Update this file
    before year-end: multi-expiry assets tracked in December carry January
    expiries, so next year's holidays must be present before those expiries are
    first seen. NSE publishes the next year's holiday list in October or November.

    ⚠ DELIBERATELY A FUNCTION, NOT A MODULE-LEVEL CONSTANT. A constant would make
    every importer read the file at import time, which none of them do today.
    Consumers keep their own `_HOLIDAYS = load_holidays()` line, so the load
    happens exactly where it happened before.

    `iv_calculator.py` additionally derives `_HOLIDAYS_NP` (a `datetime64[D]`
    array for `np.busday_count`) from the result. That stays there — it is
    specific to how the fractional day count works, not to what a holiday is, and
    numpy has no place here. (`oi.py` derived one too until 2026-11-14, for the
    urgency and freshness curves; the integer counter it uses now takes the set.)
    """
    holidays = set()
    try:
        with open(path) as f:
            for line in f:
                line = line.split('#')[0].strip()
                if line:
                    holidays.add(datetime.strptime(line, '%d/%m/%Y').date())
    except FileNotFoundError:
        logger.warning(
            f"holidays.txt not found at {path} — trading-day counts will exclude "
            f"weekends only"
        )
    return frozenset(holidays)


def is_trading_day(day: date, holidays: frozenset) -> bool:
    """
    Is the market open on this date at all? Weekday AND not a holiday.

    ⚠ THE CALENDAR QUESTION, NOT THE SCHEDULE QUESTION. This says whether the
    market trades on a given date. Whether a SERVICE should be working right now
    additionally depends on the configured window and on `enabled`, and that
    composition belongs to `scheduler.should_run_now` — see the box there.

    Holidays arrive as an argument rather than being loaded here, matching
    `analytics.temporal`'s discipline: the caller owns when the file is read, so
    a long-running process is not re-reading it per call.
    """
    return day.weekday() < 5 and day not in holidays
