#!/usr/bin/env python3
"""
Expiry-cache inspector.

`engine.get_expiry_list` caches each asset's expiry list in the `expiry_cache`
table of options_database.db, served until 00:00 the day after that asset's own
cadence weekday (Wednesday for NSE, Friday for Sensex). This reports what is in
there and, more usefully, whether it can still feed the collection loop.

Why the last column matters. `collect_asset` slices the first `number_expiries`
LIVE expiries and the engine publishes one snapshot_ready per stored expiry. The
IV layer buffers a whole cycle — the full collection after the close, once a day
— and needs two expiries bracketing the 25-trading-day tenor. If an asset cannot
supply `number_expiries` live entries, its cycle comes up short and that day's IV
reading may fail to form. (GEX buffered too until 2026-11-16 and is front-month
only now.) A short cycle once wedged both calculators permanently and silently:
that is how Nifty went 97 hours and Sensex 190 hours without a GEX row while
every other screen looked normal.

--status is read-only: it opens through db.read_only (mode=ro URI), so it is safe
to run at any time, including during a live session.

    python -m tools.refresh_expiry_cache --status
    python -m tools.refresh_expiry_cache --status --all
    python -m tools.refresh_expiry_cache --clear
    python -m tools.refresh_expiry_cache --clear --asset 51 --segment IDX_I

--clear EXPIRES the cached rows rather than deleting them, so that the engine's
own stale-list fallback survives an API failure — see clear_cache(). It performs
NO API call: the engine refetches lazily on its next collection pass, reusing its
existing fetch, retry, rate-limit and write path.

Double-click wrappers: refresh_expiries.command (macOS), refresh_expiries.bat.
"""
import argparse
import json
import os
import sys
from datetime import date, datetime

# Project root: one level up from tools/. Must be on sys.path before the project
# imports below, in case this is run by path rather than with -m
# (`python tools/refresh_expiry_cache.py`, where sys.path[0] is tools/).
# Unaffected by the move — this file sat one level down in scripts/ too.
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from store import db
from analytics import temporal
from config.asset_config import get_all_assets, underlying_symbol

SOURCE_DB = os.path.join(PROJECT_ROOT, 'data', 'options_database.db')
WEEKDAY_NAME = ('Monday', 'Tuesday', 'Wednesday', 'Thursday',
                'Friday', 'Saturday', 'Sunday')


def _load_cache_rows(source_db):
    """{(asset_id, segment_code): (expiries, cached_at, expires_at)}"""
    rows = {}
    with db.read_only(source_db) as conn:
        for aid, seg, ex_json, cached_at, expires_at in conn.execute(
                "SELECT asset_id, segment_code, expiry_dates, cached_timestamp, "
                "cache_expires_at FROM expiry_cache"):
            try:
                expiries = sorted(json.loads(ex_json))
            except (TypeError, ValueError):
                expiries = None          # unparseable — reported, not crashed on
            rows[(aid, seg)] = (expiries, cached_at, expires_at)
    return rows


def _describe(asset, cached, today, now):
    """One row of the report for one asset."""
    symbol = underlying_symbol(asset.asset_id, asset.segment_code)
    needed = int(asset.number_expiries)
    cadence = WEEKDAY_NAME[temporal.expiry_cadence_weekday(asset.exchange)]

    # NOT CACHED is not a fault. The engine caches lazily, one asset at a time
    # as it sweeps, so a cold start legitimately shows most assets empty. Only a
    # list that IS cached and still cannot fill the cycle is a problem — treating
    # 'pending' as trouble buries the two real cases in eighty false alarms.
    if cached is None:
        return dict(name=asset.asset_name, symbol=symbol, needed=needed,
                    cadence=cadence, cached_at='—', expires_at='—',
                    state='pending', status='pending', total=0, live=0, past=0,
                    note='not cached yet — fetches on the next collection pass')

    expiries, cached_at, expires_at = cached
    if expiries is None:
        return dict(name=asset.asset_name, symbol=symbol, needed=needed,
                    cadence=cadence, cached_at=str(cached_at)[:19],
                    expires_at=str(expires_at)[:19], state='UNREADABLE',
                    status='unreadable', total=0, live=0, past=0,
                    note='expiry_dates is not valid JSON')

    live = [e for e in expiries if e >= today]
    past = [e for e in expiries if e < today]

    try:
        state = 'EXPIRED' if now >= datetime.fromisoformat(expires_at) else 'valid'
    except (TypeError, ValueError):
        state = 'BAD DATE'

    note = ''
    if past:
        note = f"carrying {len(past)} past: {', '.join(past)}"
    if len(live) < needed:
        note = (f"ONLY {len(live)} LIVE, NEEDS {needed}"
                + (f" — {note}" if note else ""))

    return dict(name=asset.asset_name, symbol=symbol, needed=needed,
                cadence=cadence, cached_at=str(cached_at)[:19],
                expires_at=str(expires_at)[:19], state=state,
                status='ok' if len(live) >= needed else 'short',
                total=len(expiries), live=len(live), past=len(past),
                note=note)


def report(source_db=SOURCE_DB, verbose=False):
    """Print the cache report. Returns the number of assets in trouble."""
    print("=" * 100)
    print("  QuantChain — expiry cache status")
    print("=" * 100)

    if not os.path.exists(source_db):
        print(f"\n  No options database at {source_db}")
        print("  Nothing is cached yet. The engine builds it on first run.\n")
        return 0

    today = date.today().isoformat()
    now = datetime.now()
    print(f"  as of {now:%Y-%m-%d %H:%M:%S} ({WEEKDAY_NAME[now.weekday()]})")
    print()

    try:
        cache_rows = _load_cache_rows(source_db)
    except Exception as exc:
        print(f"  Could not read expiry_cache: {type(exc).__name__}: {exc}\n")
        return 1

    assets = get_all_assets()
    described = [_describe(a, cache_rows.get((a.asset_id, a.segment_code)),
                           today, now) for a in assets]

    troubled = [d for d in described
                if d['status'] in ('short', 'unreadable') or d['past']]
    pending = [d for d in described if d['status'] == 'pending']

    # 20-wide for the two timestamp columns: an ISO datetime trimmed to [:19] is
    # exactly 19 characters, so 17 ran them into each other.
    header = (f"  {'ASSET':<14} {'CADENCE':<10} {'CACHED':<20} {'SERVED UNTIL':<20} "
              f"{'STATE':<10} {'LIVE/NEED':>10}")
    shown = described if verbose else troubled
    if shown:
        print(header)
        print("  " + "-" * 96)
        for d in sorted(shown, key=lambda r: (r['status'] == 'ok', r['name'])):
            flag = '  <<' if d['status'] in ('short', 'unreadable') or d['past'] else ''
            print(f"  {d['name']:<14} {d['cadence']:<10} {d['cached_at']:<20} "
                  f"{d['expires_at']:<20} {d['state']:<10} "
                  f"{d['live']:>4}/{d['needed']:<5}{flag}")
            if d['note']:
                print(f"      {d['note']}")
        print()

    print("-" * 100)
    print(f"  assets configured        : {len(assets)}")
    print(f"  cached                   : {len(assets) - len(pending)}")
    print(f"  not cached yet           : {len(pending)}   (normal after a reset — fetched as the engine sweeps)")
    print(f"  carrying a past expiry   : {sum(1 for d in described if d['past'])}")
    print(f"  cached but CANNOT fill   : {sum(1 for d in described if d['status'] == 'short')}")
    print("-" * 100)

    if not troubled:
        print("\n  No cached list is short or stale. Nothing to do.\n")
    else:
        print("\n  The assets marked << have a cached list that cannot fill their")
        print("  collection cycle. The daily IV reading needs that cycle, so those")
        print("  assets may get no IV reading until the cache refreshes. Clearing it")
        print("  forces a refetch on the next collection pass.\n")

    if not verbose:
        print("  (run with --all to list every asset)\n")
    return len(troubled)


def clear_cache(source_db=SOURCE_DB, asset_id=None, segment_code=None):
    """
    Force a refetch by EXPIRING the cached rows — not deleting them.

    ⚠ EXPIRE, NOT DELETE, and the difference is load-bearing. Both make the next
    get_expiry_list call a cache miss, so both achieve the refetch. But when that
    fetch FAILS, engine.py's failure branch looks for an existing cached row and
    serves the stale list rather than giving up (engine.py, "Extend existing
    cache on API failure"). Delete the row and that fallback finds nothing,
    returns [], and collect_asset stores NOTHING for the asset until the API
    recovers — trading a stale-but-mostly-usable list for no collection at all.
    Expiring keeps the safety net.

    The past-expiry filter in get_expiry_list means a stale list served this way
    still cannot hand a dead expiry to the collector.

    Returns the number of rows expired.
    """
    if not os.path.exists(source_db):
        return 0

    # Any past timestamp works; this one is self-explanatory in the table.
    stamp = datetime(1970, 1, 1).isoformat()

    sql = "UPDATE expiry_cache SET cache_expires_at = ?"
    params = [stamp]
    if asset_id is not None:
        sql += " WHERE asset_id = ? AND segment_code = ?"
        params += [asset_id, segment_code]

    # One short transaction. SQLite is in WAL mode, so this takes the write lock
    # between the engine's own transactions rather than blocking it.
    with db.read_write(source_db) as conn:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.rowcount


def main():
    parser = argparse.ArgumentParser(
        description="Inspect or refresh the engine's cached option-expiry lists.")
    parser.add_argument('--status', action='store_true',
                        help="show cache state (default; nothing is modified)")
    parser.add_argument('--all', action='store_true',
                        help="list every asset, not only the ones in trouble")
    parser.add_argument('--clear', action='store_true',
                        help="expire cached lists so the engine refetches them")
    parser.add_argument('--asset', type=int, metavar='ID',
                        help="clear one asset only (requires --segment)")
    parser.add_argument('--segment', metavar='CODE',
                        help="segment code of --asset, e.g. IDX_I or NSE_EQ")
    parser.add_argument('--yes', action='store_true',
                        help="skip the confirmation prompt")
    parser.add_argument('--source-db', default=SOURCE_DB,
                        help=f"options database path (default: {SOURCE_DB})")
    args = parser.parse_args()

    if args.asset is not None and not args.segment:
        parser.error("--asset requires --segment (asset_id alone is not unique: "
                     "id 25 is BankNifty on IDX_I and ADANIENT on NSE_EQ)")

    report(source_db=args.source_db, verbose=args.all)

    if not args.clear:
        return 0

    # Counted, never hardcoded — the roster changes (Nifty and Sensex were
    # removed 2026-08-10) and a stale number in a confirmation prompt misleads
    # the operator about what they are about to clear.
    target = (f"asset {args.asset}/{args.segment}" if args.asset is not None
              else f"ALL {len(get_all_assets())} assets")
    print("=" * 100)
    print(f"  CLEAR — expire the cached expiry list for {target}")
    print("=" * 100)
    print("  The engine refetches lazily, one asset at a time, on its next")
    print("  collection pass. Nothing is fetched by this script.")
    print()

    if not args.yes:
        try:
            if input("  Type YES (uppercase) to confirm: ").strip() != 'YES':
                print("\n  Aborted. Nothing was changed.\n")
                return 0
        except EOFError:
            print("\n  No input available — aborted. Use --yes to skip the prompt.\n")
            return 1

    expired = clear_cache(source_db=args.source_db, asset_id=args.asset,
                          segment_code=args.segment)
    print(f"\n  Expired {expired} cached expiry list(s).")
    print("  The engine picks this up on its next collection pass; if it is")
    print("  outside the collection window, that is tomorrow morning.\n")
    return 0


if __name__ == '__main__':
    sys.exit(main())
