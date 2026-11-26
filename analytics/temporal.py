"""
Trading-calendar arithmetic — the time measurements the scorer and the IV layer share.

    count_trading_days(start, end, holidays)           -> int    strictly after start, through end
    days_remaining(ts, expiry, holidays, holidays_np)  -> float  FRACTIONAL days to expiry close
    trading_hours_between(a, b, holidays, holidays_np) -> float  in-session hours between two instants
    total_cycle_days(expiry, cadence_wd, holidays)     -> 22 | 5
    expiry_cadence_weekday(exchange)                   -> 3 BSE | 1 NSE

NO MULTIPLIERS LIVE HERE ANY MORE (2026-11-14). `urgency_multiplier` and
`freshness_factor` — the two curves that turned time into a weight on the
conviction score — were deleted together with the score itself. What the scorer
stores instead is the plain measurement: `days_to_expiry`, `call_days_since_shift`
and `put_days_since_shift`, all integer trading-day counts from
`count_trading_days`. Whether time since a shift or time to expiry predicts
anything is a question for measurement, not a curve to assume.

ONE TRADING DAY = 6.25 HOURS
    09:15-15:30 IST is 6h15m. This was the literal 6.0 in three places, which
    made a day worth 6.25h when measured from the clock (the partial start/end
    days) but 6.0h when counted as a whole day — the same day valued two
    different ways depending on where it fell in the interval, compounding a
    15-minute error per intervening day across a 22-day cycle.

HOLIDAYS ARRIVE AS ARGUMENTS, NEVER READ FROM A FILE HERE
    `analytics/` is pure calculation: no I/O, no project imports, every function
    total in its arguments. The holiday set (and, where np.busday_count needs it,
    its numpy counterpart) is passed in by the caller, which owns
    `market.market_calendar.load_holidays()` and decides when the file is read.
    Same discipline as `total_cycle_days` taking `cadence_wd` rather than
    deriving it, and `conviction(direction, streak)` taking both.

WHY THIS LIVES HERE
    Extracted from ComponentCalculator on 2026-08-05, where five of the six were
    methods that never touched `self`; verified by differential against
    production output at the time. `count_trading_days` joined on 2026-11-14 from
    iv_calculator, where it read the module-level holiday set.
"""

import calendar
import logging
from datetime import date, datetime, timedelta

import numpy as np

logger = logging.getLogger(__name__)

# 09:15-15:30 IST. See the module docstring for why this is 6.25 and not 6.0.
TRADING_HOURS_PER_DAY = 6.25


def count_trading_days(start: date, end: date, holidays: frozenset) -> int:
    """
    Trading days strictly AFTER `start`, up to and INCLUDING `end`. Mon-Fri,
    holidays excluded. 0 when `end` is on or before `start`.

    One counter, three callers:

        days_to_expiry            start = today,           end = expiry   (oi.py)
        {side}_days_since_shift   start = last shift day,  end = today    (oi.py)
        CM-25 bracket DTE         start = snapshot day,    end = expiry   (iv_calculator)

    So an expiry reads 0 on its own expiry day and 1 the day before; a wall that
    shifted this morning reads 0 and 1 on the next trading day. INTEGER,
    deliberately: these SELECT and LABEL, they do not measure vega —
    `days_remaining` below is the fractional count for that, and the two must
    not be unified (see the ⚠ block in iv_calculator._run_cm_pipeline).

    Moved here from iv_calculator on 2026-11-14, where it read the module-level
    holiday set; `analytics/` does no I/O, so the set arrives as an argument.
    """
    count = 0
    d = start + timedelta(days=1)
    while d <= end:
        if d.weekday() < 5 and d not in holidays:
            count += 1
        d += timedelta(days=1)
    return count


def trading_hours_between(start_dt: datetime, end_dt: datetime,
                          holidays: frozenset, holidays_np) -> float:
    """
    Trading hours between two instants — Mon-Fri 09:15-15:30 IST, holidays excluded.

    Direction-agnostic: it measures the gap between `start_dt` and `end_dt` and has
    no idea what either one represents. Its one production caller today is
    `days_remaining` (start = now, end = expiry 15:30); the freshness curve deleted
    on 2026-11-14 called it the other way round (start = last shift, end = now).
    The branches below are therefore named for their POSITION IN THE INTERVAL,
    never for a real-world day.

    WHY THREE BRANCHES: a trading day is 6.25h out of 24, so two timestamps cannot
    simply be subtracted. Only the in-session slices count, which means a partial
    slice at each end and whole days in the middle.

    DO NOT DELETE THE END-DAY BRANCH. For `days_remaining` it is redundant — the
    end is always 15:30, so counting the end day whole gives the identical answer.
    But the function is direction-agnostic by contract, and a caller passing an
    arbitrary "now" as the end would be credited with hours that have not happened
    yet: a Mon 11:00 -> Wed 14:00 span is 15.50h, and folding the end day into the
    whole-day count returns 17.00h. Pinned by test_the_end_day_branch_is_load_bearing.

    `holidays` is a frozenset of date objects; `holidays_np` the same dates as a
    datetime64[D] array for np.busday_count. Both are supplied by the caller —
    see the module docstring.
    """
    if end_dt <= start_dt:
        return 0.0

    start_date = start_dt.date()
    end_date = end_dt.date()
    total_hours = 0.0

    if start_date == end_date:
        if start_date.weekday() < 5 and start_date not in holidays:
            lo = max(start_dt, start_dt.replace(hour=9, minute=15, second=0, microsecond=0))
            hi = min(end_dt, start_dt.replace(hour=15, minute=30, second=0, microsecond=0))
            if hi > lo:
                total_hours = (hi - lo).total_seconds() / 3600
    else:
        # Partial START day — from start_dt (or the open, whichever is later) to close
        if start_date.weekday() < 5 and start_date not in holidays:
            lo = max(start_dt, start_dt.replace(hour=9, minute=15, second=0, microsecond=0))
            hi = start_dt.replace(hour=15, minute=30, second=0, microsecond=0)
            if hi > lo:
                total_hours += (hi - lo).total_seconds() / 3600
        # WHOLE trading days strictly between the start and end dates
        next_day = start_date + timedelta(days=1)
        if next_day < end_date:
            n_busdays = int(np.busday_count(next_day, end_date, holidays=holidays_np))
            total_hours += n_busdays * TRADING_HOURS_PER_DAY
        # Partial END day — from the open to end_dt (or the close, whichever is earlier)
        if end_date.weekday() < 5 and end_date not in holidays:
            lo = end_dt.replace(hour=9, minute=15, second=0, microsecond=0)
            hi = min(end_dt, end_dt.replace(hour=15, minute=30, second=0, microsecond=0))
            if hi > lo:
                total_hours += (hi - lo).total_seconds() / 3600

    return total_hours


def days_remaining(curr_timestamp: str, expiry: str,
                   holidays: frozenset, holidays_np) -> float:
    """
    FRACTIONAL trading days remaining until expiry close. Mon-Fri 09:15-15:30 IST,
    holidays excluded; one day = 6.25 hours.

    NOT an integer day count. The value is trading hours between now and expiry
    close, divided by the session length, so it tracks the clock minute by minute.
    On Thu 30 Jul with expiry Tue 4 Aug 15:30:

        09:15 -> 25.00 h remaining -> 4.0000
        10:00 -> 24.25 h remaining -> 3.8800
        13:00 -> 21.25 h remaining -> 3.4000

    Its caller is the IV quote gate (iv_calculator._run_cm_pipeline), which divides
    by 252 for the vega's T in years. It must stay fractional — a whole-day count
    would be right at 09:15 and wrong for every minute after it; the integer
    `count_trading_days` above is for selecting and labelling, not measuring.

    Expiry closes at 15:30 (was 15:15 — fixed to match the collection engine window).
    """
    try:
        curr_dt   = datetime.fromisoformat(curr_timestamp)
        expiry_dt = datetime.strptime(expiry, '%Y-%m-%d').replace(
            hour=15, minute=30, second=0, microsecond=0)
        if expiry_dt <= curr_dt:
            return 0.1
        total_hours = trading_hours_between(curr_dt, expiry_dt, holidays, holidays_np)
        return max(0.1, total_hours / TRADING_HOURS_PER_DAY)
    except Exception as e:
        logger.error(f"Error calculating days remaining: {e}")
        return 1.0


def expiry_cadence_weekday(exchange: str) -> int:
    """
    Weekday the asset's expiries land on: Thursday (3) for BSE (Sensex),
    Tuesday (1) for NSE (everything else). Market-structure assumption, read
    from the asset's exchange rather than from the expiry date, because a
    holiday-shifted expiry lands on a different weekday.

    Takes the exchange rather than looking a symbol up in asset metadata: this is
    the one method of the six that touched `self`, and the caller already holds
    the value.
    """
    return 3 if exchange == 'BSE' else 1


def total_cycle_days(expiry: str, cadence_wd: int, holidays: frozenset) -> int:
    """
    Cycle length in trading days: monthly = 22, weekly = 5.

    A monthly expiry is the last cadence-weekday of the month (Tuesday for
    NSE, Thursday for Sensex), shifted back over weekends + holidays to the
    previous trading day when that day is closed. `cadence_wd` is passed in
    (not read off the expiry date) so a holiday-shifted monthly — whose own
    weekday is no longer the cadence day — is still classified correctly.

    No production caller since 2026-11-14, when the urgency multiplier it
    normalised was deleted. Kept, with its weekly branch, for the day Nifty and
    Sensex — the two instruments with weekly expiries, removed from the roster on
    2026-08-10 — return.
    """
    d = datetime.strptime(expiry, '%Y-%m-%d').date()
    last_day = calendar.monthrange(d.year, d.month)[1]
    # Nominal last cadence-weekday of the month.
    last_cadence = max(
        day for day in range(last_day, last_day - 7, -1)
        if datetime(d.year, d.month, day).weekday() == cadence_wd
    )
    monthly_date = datetime(d.year, d.month, last_cadence).date()
    # NSE/BSE roll a holiday expiry back to the previous trading day.
    while monthly_date.weekday() >= 5 or monthly_date in holidays:
        monthly_date -= timedelta(days=1)
    return 22 if d == monthly_date else 5
