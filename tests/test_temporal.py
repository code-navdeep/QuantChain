"""
analytics/temporal.py — the trading-calendar arithmetic.

Pins the DOCUMENTED values, not a differential: the code these were extracted
from no longer exists, so there is nothing left to compare against. Every
expected number here is derived from the stated design or from arithmetic that
can be checked by hand, never from running the implementation and recording what
it printed.

The urgency and freshness curves this file used to pin were deleted on
2026-11-14 with the score they weighted. What replaced them is `count_trading_days`,
an integer count, and its section below pins the boundaries that matter: the
shift day and the expiry day read 0, the next trading day reads 1, weekends and
holidays are not counted, and an end before the start is 0 rather than negative.

Holidays are passed as an EMPTY set almost everywhere, so these assertions are
independent of data/holidays.txt and cannot break when that file is updated for
a new year. One test passes a real holiday, to prove they are honoured.

Every date fixture asserts its own weekday first. A test that silently drifted
onto the wrong day of the week would still pass while testing nothing.
"""
import os
import sys
from datetime import date, datetime

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from analytics import temporal as T

NO_HOL = frozenset()
NO_HOL_NP = np.array([], dtype='datetime64[D]')

FULL_SESSION = 6.25          # 09:15-15:30


# ---------------------------------------------------- trading-day count
def test_the_same_day_counts_zero():
    """
    start exclusive, end inclusive: today -> today is 0. An expiry reads 0 on
    its own expiry day; a wall that shifted this morning reads 0.
    """
    d = date(2026, 6, 1)
    assert d.weekday() == 0, "fixture must be a Monday"
    assert T.count_trading_days(d, d, NO_HOL) == 0


def test_the_next_trading_day_counts_one():
    mon, tue = date(2026, 6, 1), date(2026, 6, 2)
    assert mon.weekday() == 0 and tue.weekday() == 1
    assert T.count_trading_days(mon, tue, NO_HOL) == 1


def test_a_weekend_is_not_counted():
    """Friday -> Monday is ONE trading day, not three calendar days."""
    fri, mon = date(2026, 6, 5), date(2026, 6, 8)
    assert fri.weekday() == 4 and mon.weekday() == 0
    assert T.count_trading_days(fri, mon, NO_HOL) == 1


def test_a_holiday_removes_a_day():
    mon, wed = date(2026, 6, 1), date(2026, 6, 3)
    tue = date(2026, 6, 2)
    assert T.count_trading_days(mon, wed, NO_HOL) == 2
    assert T.count_trading_days(mon, wed, frozenset({tue})) == 1


def test_an_end_before_the_start_counts_zero():
    """A passed expiry reads 0, never negative."""
    assert T.count_trading_days(date(2026, 6, 3), date(2026, 6, 1), NO_HOL) == 0


def test_a_whole_week_is_five():
    fri_before, fri = date(2026, 5, 29), date(2026, 6, 5)
    assert fri_before.weekday() == 4 and fri.weekday() == 4
    assert T.count_trading_days(fri_before, fri, NO_HOL) == 5


# ------------------------------------------------------- trading hours
def test_zero_or_reversed_interval_is_zero():
    t = datetime(2026, 6, 1, 11, 0)
    assert T.trading_hours_between(t, t, NO_HOL, NO_HOL_NP) == 0.0
    assert T.trading_hours_between(t, datetime(2026, 5, 1, 11, 0), NO_HOL, NO_HOL_NP) == 0.0


def test_one_whole_session_is_6_25_hours():
    d = datetime(2026, 6, 1)
    assert d.weekday() == 0, "fixture must be a Monday"
    lo = d.replace(hour=9, minute=15)
    hi = d.replace(hour=15, minute=30)
    assert T.trading_hours_between(lo, hi, NO_HOL, NO_HOL_NP) == FULL_SESSION


def test_out_of_session_edges_contribute_nothing():
    """Before the open and after the close are not tradeable time."""
    d = datetime(2026, 6, 1)
    assert d.weekday() == 0
    # 08:00 -> 09:15 is entirely pre-open
    assert T.trading_hours_between(d.replace(hour=8), d.replace(hour=9, minute=15),
                                   NO_HOL, NO_HOL_NP) == 0.0
    # 15:30 -> 23:00 is entirely post-close
    assert T.trading_hours_between(d.replace(hour=15, minute=30), d.replace(hour=23),
                                   NO_HOL, NO_HOL_NP) == 0.0
    # 08:00 -> 23:00 clamps to exactly one session
    assert T.trading_hours_between(d.replace(hour=8), d.replace(hour=23),
                                   NO_HOL, NO_HOL_NP) == FULL_SESSION


def test_weekend_is_skipped():
    fri = datetime(2026, 6, 5, 15, 30)
    mon = datetime(2026, 6, 8, 9, 15)
    assert fri.weekday() == 4 and mon.weekday() == 0, "fixtures must be Fri and Mon"
    assert T.trading_hours_between(fri, mon, NO_HOL, NO_HOL_NP) == 0.0


def test_the_end_day_branch_is_load_bearing():
    """
    The case the docstring warns about. Mon 11:00 -> Wed 14:00:

        Mon 11:00 -> 15:30   = 4.50 h   (partial start day)
        Tue whole session    = 6.25 h
        Wed 09:15 -> 14:00   = 4.75 h   (partial END day)
                               ------
                               15.50 h

    Folding the end day into the whole-day count gives 17.00h instead, which
    decays every thesis faster than it should. Hand-computed, not recorded.
    """
    mon = datetime(2026, 6, 1, 11, 0)
    wed = datetime(2026, 6, 3, 14, 0)
    assert mon.weekday() == 0 and wed.weekday() == 2, "fixtures must be Mon and Wed"
    assert T.trading_hours_between(mon, wed, NO_HOL, NO_HOL_NP) == pytest.approx(15.50)


def test_a_holiday_removes_a_whole_session():
    """Same span, one mid-week holiday: 15.50h - 6.25h = 9.25h."""
    mon = datetime(2026, 6, 1, 11, 0)
    wed = datetime(2026, 6, 3, 14, 0)
    tue = datetime(2026, 6, 2).date()
    hol = frozenset({tue})
    hol_np = np.array([tue], dtype='datetime64[D]')
    assert T.trading_hours_between(mon, wed, hol, hol_np) == pytest.approx(15.50 - FULL_SESSION)


# ---------------------------------------------------------- days remaining
def test_expiry_already_past_returns_the_floor():
    assert T.days_remaining("2026-06-10T11:00:00", "2026-06-01", NO_HOL, NO_HOL_NP) == 0.1


def test_days_remaining_is_fractional_and_tracks_the_clock():
    """
    Not an integer count. Same day, expiry at that day's 15:30:
        09:15 -> a full session remains -> 1.0000
        13:00 -> 2.50 h remains         -> 0.4000
    """
    d = datetime(2026, 6, 1)
    assert d.weekday() == 0
    assert T.days_remaining("2026-06-01T09:15:00", "2026-06-01",
                            NO_HOL, NO_HOL_NP) == pytest.approx(1.0)
    assert T.days_remaining("2026-06-01T13:00:00", "2026-06-01",
                            NO_HOL, NO_HOL_NP) == pytest.approx(2.50 / FULL_SESSION)


def test_malformed_input_falls_back_to_one_day():
    for ts, exp in [("not-a-date", "2026-06-01"), ("2026-06-01T10:00:00", "nope"), ("", "")]:
        assert T.days_remaining(ts, exp, NO_HOL, NO_HOL_NP) == 1.0


# ------------------------------------------------------------- cadence
def test_cadence_weekday():
    assert T.expiry_cadence_weekday('BSE') == 3     # Sensex expires Thursday
    assert T.expiry_cadence_weekday('NSE') == 1     # everything else Tuesday
    assert T.expiry_cadence_weekday('anything') == 1


# ---------------------------------------------------------- cycle length
def test_last_cadence_weekday_of_month_is_monthly():
    """2026-07-28 is the last Tuesday of July -> monthly (22)."""
    d = datetime(2026, 7, 28)
    assert d.weekday() == 1, "fixture must be a Tuesday"
    assert T.total_cycle_days("2026-07-28", 1, NO_HOL) == 22


def test_an_earlier_cadence_weekday_is_weekly():
    d = datetime(2026, 7, 21)
    assert d.weekday() == 1
    assert T.total_cycle_days("2026-07-21", 1, NO_HOL) == 5


def test_a_holiday_rolls_the_monthly_back_a_day():
    """
    If the nominal last cadence-weekday is closed, the exchange rolls the expiry
    BACK — so the day before becomes the monthly, and the nominal day is not.
    """
    nominal = datetime(2026, 7, 28)
    assert nominal.weekday() == 1
    hol = frozenset({nominal.date()})
    assert T.total_cycle_days("2026-07-27", 1, hol) == 22    # rolled-back day IS monthly
    assert T.total_cycle_days("2026-07-28", 1, hol) == 5     # closed day is not
