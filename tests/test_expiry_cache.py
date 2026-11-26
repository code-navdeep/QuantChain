"""
The expiry cache: how long a cached list is served, and what get_expiry_list
refuses to return.

Both properties here fail SILENTLY. A cadence-blind deadline and a stale-served
list produce no exception and nothing on screen — the asset simply stopped
producing GEX and IV rows while its Scores row, walls, conviction and alerts
all keep updating normally. Measured 2026-08-07 before the fix: Nifty had
written no GEX row for 97 hours and Sensex for 190, against a 0-second lag on
all 84 other assets.

WHAT WENT WRONG, both halves:

  CADENCE. The deadline was hardcoded to "next Tuesday 4 PM" for every asset.
  Sensex is the sole BSE asset and expires THURSDAY, so it was served a list
  containing its dead Thursday expiry every Friday, Monday and Tuesday — three
  trading days a week, every week.

  MIDNIGHT. The exchange still lists an expiry ON its expiry day, so a refetch
  landing that afternoon re-caches a date that dies hours later. This was masked
  only because the collection window closes at 15:30 and get_expiry_list has
  exactly one caller inside it, so nothing was awake at 16:00 — an accident of
  scheduling, not a design. With schedule_config.json "enabled": false the
  services run continuously and the 16:01 refetch does happen.

Every date fixture asserts its own weekday first: a fixture that drifted onto the
wrong day would otherwise pass while testing nothing (same discipline as
test_temporal.py).

Constructs no PersonalDhanClient — its __init__ binds ZMQ on 0.0.0.0:5555, which
a test has no business opening. No database, no network.
"""
import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import engine
from services.engine import PersonalDhanClient

MON, TUE, WED, THU, FRI, SAT, SUN = range(7)


@pytest.fixture
def client():
    """A PersonalDhanClient with no __init__ — nothing bound, nothing opened."""
    return PersonalDhanClient.__new__(PersonalDhanClient)


@pytest.fixture
def at(monkeypatch):
    """Pin datetime.now() inside engine to a chosen moment."""
    real = engine.datetime

    def _at(moment):
        class Frozen(real):
            @classmethod
            def now(cls, tz=None):
                return moment
        monkeypatch.setattr(engine, 'datetime', Frozen)
        return moment
    return _at


# ============================================================================
# The deadline — cadence
# ============================================================================
def test_nse_expires_the_day_after_tuesday(client, at):
    """NSE rolls on Tuesday, so the cache dies at 00:00 Wednesday."""
    moment = datetime(2026, 8, 5, 11, 30)          # Wednesday
    assert moment.weekday() == WED
    at(moment)
    assert client._expiry_cache_deadline('NSE') == datetime(2026, 8, 12, 0, 0)


def test_bse_expires_the_day_after_THURSDAY(client, at):
    """
    ⚠ THE ONE TO KEEP. Sensex is the only BSE asset and rolls on Thursday.
    Hardcode Tuesday here again and Sensex silently serves a dead expiry every
    Friday, Monday and Tuesday — which is exactly what it did.
    """
    moment = datetime(2026, 8, 5, 11, 30)          # Wednesday
    assert moment.weekday() == WED
    at(moment)
    assert client._expiry_cache_deadline('BSE') == datetime(2026, 8, 7, 0, 0)


def test_the_two_cadences_do_not_agree(client, at):
    """If these ever match, the cadence lookup has been collapsed away."""
    moment = datetime(2026, 8, 5, 11, 30)
    at(moment)
    assert (client._expiry_cache_deadline('NSE')
            != client._expiry_cache_deadline('BSE'))


def test_unknown_exchange_takes_the_nse_cadence(client, at):
    """
    expiry_cadence_weekday returns 1 for anything that is not 'BSE', so an asset
    missing from the registry keeps exactly the behaviour every asset had before
    the fix. Not a fallback added here — the rule already says so.
    """
    moment = datetime(2026, 8, 5, 11, 30)
    at(moment)
    assert client._expiry_cache_deadline('') == client._expiry_cache_deadline('NSE')


@pytest.mark.parametrize("day,cadence_wd,exchange", [
    (d, wd, ex)
    for d in range(7)
    for wd, ex in ((TUE, 'NSE'), (THU, 'BSE'))
])
def test_deadline_always_lands_the_day_after_the_cadence_day(client, at, day,
                                                             cadence_wd, exchange):
    base = datetime(2026, 8, 3, 11, 30)            # Monday
    assert base.weekday() == MON
    moment = base + timedelta(days=day)
    at(moment)
    got = client._expiry_cache_deadline(exchange)

    assert got.hour == got.minute == got.second == got.microsecond == 0
    assert (got - timedelta(days=1)).weekday() == cadence_wd
    assert got > moment                             # never born expired
    assert got - moment <= timedelta(days=7)        # never more than a cycle


# ============================================================================
# The deadline — midnight, not 16:00
# ============================================================================
def test_cache_survives_the_cadence_afternoon(client, at):
    """
    ⚠ THE CASE THAT MOTIVATED THE CHANGE. Under "next Tuesday 4 PM" the cache
    had JUST expired at this moment, so a continuously-running engine refetched
    here — and the exchange still lists the expiry on its expiry day, so the
    dying date was re-cached for another full cycle.
    """
    moment = datetime(2026, 8, 4, 16, 1)           # Tuesday, after 16:00
    assert moment.weekday() == TUE
    at(moment)
    deadline = client._expiry_cache_deadline('NSE')
    assert deadline == datetime(2026, 8, 5, 0, 0)
    assert deadline > moment, "a 16:00 boundary would have refetched here"


def test_on_the_cadence_day_the_deadline_is_tomorrow(client, at):
    """No special case for 'today is the cadence day' — midnight makes it fall out."""
    for hour in (0, 9, 15, 16, 23):
        moment = datetime(2026, 8, 6, hour, 0)     # Thursday
        assert moment.weekday() == THU
        at(moment)
        assert client._expiry_cache_deadline('BSE') == datetime(2026, 8, 7, 0, 0)


def test_the_sensex_regression(client, at):
    """
    The real cache row: fetched Wed 2026-07-29, and Sensex's 2026-07-30 expiry
    died the next day. The old deadline (2026-08-04 16:00) went on serving it;
    the new one expires the morning after.
    """
    moment = datetime(2026, 7, 29, 9, 15)          # Wednesday
    assert moment.weekday() == WED
    at(moment)

    old_deadline = datetime(2026, 8, 4, 16, 0)     # what was actually stored
    sensex_expiry_dies = datetime(2026, 7, 30, 15, 30)
    assert old_deadline > sensex_expiry_dies, "fixture no longer reproduces the bug"

    assert client._expiry_cache_deadline('BSE') == datetime(2026, 7, 31, 0, 0)


# ============================================================================
# The stale-serve retry
# ============================================================================
@pytest.mark.parametrize("day", range(7))
def test_stale_retry_is_always_tomorrow(client, at, day):
    """
    ⚠ Serving a known-stale list is a degradation, and one refused request must
    not buy a full cycle of it. It did: a single failure at the roll extended
    Nifty's and Sensex's lists by seven days apiece.
    """
    base = datetime(2026, 8, 3, 11, 30)
    assert base.weekday() == MON
    moment = base + timedelta(days=day)
    at(moment)
    got = client._stale_cache_retry_deadline()

    assert got == (moment + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    assert got - moment <= timedelta(days=1)


def test_stale_retry_is_never_the_cadence_deadline(client, at):
    """They must not be quietly unified — that is the bug, restored."""
    moment = datetime(2026, 8, 5, 11, 30)          # Wednesday
    at(moment)
    assert (client._stale_cache_retry_deadline()
            != client._expiry_cache_deadline('NSE'))


# ============================================================================
# The filter
# ============================================================================
def _with_list(client, expiries):
    client._cached_or_fetched_expiry_list = lambda a, b: list(expiries)


def test_past_expiries_are_dropped(client, at):
    at(datetime(2026, 8, 7, 11, 0))                # Friday
    _with_list(client, ['2026-07-30', '2026-08-04', '2026-08-11', '2026-08-18'])
    assert client.get_expiry_list(13, 'IDX_I') == ['2026-08-11', '2026-08-18']


def test_todays_expiry_SURVIVES(client, at):
    """
    validate_input rejects `expiry_date < now.date()`, so an expiry is still
    collectable on its own expiry day. The filter must use >=, not >, or the
    front expiry vanishes on the one day it matters most.
    """
    at(datetime(2026, 8, 11, 11, 0))
    _with_list(client, ['2026-08-04', '2026-08-11', '2026-08-18'])
    assert client.get_expiry_list(13, 'IDX_I') == ['2026-08-11', '2026-08-18']


def test_the_slice_then_takes_N_LIVE_expiries(client, at):
    """
    ⚠ THE POINT OF THE FILTER. collect_asset slices [:number_expiries] AFTER
    this, so filtering first turns "5 live + 1 dead" into "6 live" — which is
    what lets the GEX/IV cycle buffer fill. Silencing the log line is the
    smaller half.
    """
    at(datetime(2026, 8, 7, 11, 0))
    nifty = ['2026-08-04', '2026-08-11', '2026-08-18', '2026-08-25',
             '2026-09-01', '2026-09-29', '2026-10-27']
    _with_list(client, nifty)

    live = client.get_expiry_list(13, 'IDX_I')
    collected = live[:6]
    assert len(collected) == 6
    assert '2026-08-04' not in collected
    assert collected[0] == '2026-08-11'


def test_an_all_past_list_returns_empty_not_an_error(client, at):
    at(datetime(2026, 8, 7, 11, 0))
    _with_list(client, ['2026-07-01', '2026-07-30'])
    assert client.get_expiry_list(13, 'IDX_I') == []


def test_an_empty_list_stays_empty(client, at):
    at(datetime(2026, 8, 7, 11, 0))
    _with_list(client, [])
    assert client.get_expiry_list(13, 'IDX_I') == []


def test_order_is_preserved(client, at):
    """collect_asset takes the FIRST n, so the ordering is load-bearing."""
    at(datetime(2026, 8, 7, 11, 0))
    ordered = ['2026-08-11', '2026-08-18', '2026-08-25']
    _with_list(client, ordered)
    assert client.get_expiry_list(13, 'IDX_I') == ordered


# ============================================================================
# Clearing the cache — tools/refresh_expiry_cache.py
# ============================================================================
from store import db                                         # noqa: E402
from tools.refresh_expiry_cache import clear_cache           # noqa: E402

FUTURE = '2099-01-01T00:00:00'


@pytest.fixture
def cache_db(tmp_path):
    """A throwaway options_database.db holding four cached expiry lists."""
    path = str(tmp_path / 'options_database.db')
    with db.read_write(path) as conn:
        conn.execute("""
            CREATE TABLE expiry_cache (
                asset_id INTEGER NOT NULL,
                segment_code TEXT NOT NULL,
                expiry_dates TEXT NOT NULL,
                cached_timestamp TIMESTAMP NOT NULL,
                cache_expires_at TIMESTAMP NOT NULL,
                PRIMARY KEY (asset_id, segment_code))""")
        for aid, seg in ((13, 'IDX_I'), (51, 'IDX_I'),
                         (25, 'IDX_I'), (25, 'NSE_EQ')):
            conn.execute(
                "INSERT INTO expiry_cache VALUES (?, ?, ?, ?, ?)",
                (aid, seg, '["2026-08-11"]', '2026-08-07T09:15:00', FUTURE))
        conn.commit()
    return path


def _rows(path):
    with db.read_only(path) as conn:
        return {(a, s): e for a, s, e in conn.execute(
            "SELECT asset_id, segment_code, cache_expires_at FROM expiry_cache")}


def test_clear_expires_every_row(cache_db):
    assert clear_cache(source_db=cache_db) == 4
    assert all(v < FUTURE for v in _rows(cache_db).values())


def test_clear_EXPIRES_it_does_not_DELETE_it(cache_db):
    """
    ⚠ THE ONE TO KEEP. Both a DELETE and an expiry make the next call a cache
    miss, so both force the refetch — and a DELETE looks like the obvious
    simplification. It is not: engine.get_expiry_list's API-failure branch looks
    for an EXISTING cached row and serves the stale list when the fetch fails.
    Delete the row and that fallback finds nothing, returns [], and collect_asset
    stores nothing at all for the asset until the API recovers.

    Nothing would appear broken until the next API failure.
    """
    before = set(_rows(cache_db))
    clear_cache(source_db=cache_db)
    assert set(_rows(cache_db)) == before, "rows were deleted, not expired"


def test_clear_one_asset_leaves_the_others_alone(cache_db):
    assert clear_cache(source_db=cache_db, asset_id=51, segment_code='IDX_I') == 1
    rows = _rows(cache_db)
    assert rows[(51, 'IDX_I')] < FUTURE
    assert rows[(13, 'IDX_I')] == FUTURE
    assert rows[(25, 'IDX_I')] == FUTURE


def test_clear_keys_on_the_COMPOSITE_id(cache_db):
    """
    asset_id alone is not unique — 25 is BankNifty on IDX_I and ADANIENT on
    NSE_EQ. Clearing by id alone would take out an unrelated instrument.
    """
    clear_cache(source_db=cache_db, asset_id=25, segment_code='IDX_I')
    rows = _rows(cache_db)
    assert rows[(25, 'IDX_I')] < FUTURE
    assert rows[(25, 'NSE_EQ')] == FUTURE, "the other segment was cleared too"


def test_clear_on_a_missing_database_is_a_no_op(tmp_path):
    assert clear_cache(source_db=str(tmp_path / 'nope.db')) == 0
