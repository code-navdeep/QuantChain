#!/usr/bin/env python3
"""
End-of-day orchestration, and the single owner of the optional-import contract.

`services/engine.py` fires `run_eod_tasks()` once per scheduled day, as soon as
`ScheduleManager.window_closed_today()` says the collection window has closed —
right after its post-close full cycle (every configured expiry of every asset,
2026-11-16), whose rows the archival and the IV replay below read. A restart
after the close does NOT run it again: the day is claimed in
`data/eod_last_run.txt` before the run starts, and a claimed day is never
re-run. Each step is idempotent on its own, but the sequence runs once. Everything here was
module-level in `engine.py` until 2026-08-07: 242 lines of orchestration plus a
wait-loop helper, none of it referencing `PersonalDhanClient`.

WHAT THIS MODULE OWNS, and why it is not only "EOD": the three sibling programs
and `tools.renew_token` are optional. Each is imported under `try/except ImportError` into an availability
flag, and every consumer skips its step with a warning rather than failing — so a
broken or missing EOD toolchain never stops collection. That degradation pattern
is the module's real responsibility, and it must exist exactly once. That is why
`ensure_historical_schema()` lives here even though it runs at STARTUP, not at
EOD: it needs the same `HistoricalExtractor` under the same guard, and giving
`engine.py` its own second copy of the try/except-and-flag dance would be the
same fact written twice.

> ### ⚠ NO `__file__` IN THIS MODULE — its location must not matter
>
> This carried `_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))`, and a
> box saying the file must therefore stay at the repository root. Both are gone as
> of 2026-08-28: the location was never the requirement, it was a proxy for the
> real one, which is that the paths resolve to `/app/data`.
>
> Reintroduce the `__file__` form here and every database path becomes
> `eod/data/…`. Nothing raises — the `os.path.exists` guards simply skip, and the
> entire 15:30 sequence does nothing at all: no archival, no backfill, no
> pruning, no token renewal. No exception, no log line, a healthy
> container. `data/` is bind-mounted at `/app/data` and every service runs with
> `WORKDIR /app`, so the plain relative form is correct in the container and in a
> dev shell alike.
>
> The three programs beside this one keep their own `PROJECT_ROOT`, and that is
> fine: each derives it one level up from itself, and they sit one level down here
> exactly as they did in `scripts/`.

> ### ⚠ EVERY IMPORT OF THEM IS PACKAGE-STYLE — do not reintroduce bare names
>
> `engine.py` once used three mechanisms for one directory: a `sys.path.insert` at
> import time plus bare-name imports (`from historical_extractor import …`,
> `import backfill_signals`, and `from renew_token import …` buried inside the
> function), alongside package-style imports.
>
> Mixing them lets the SAME FILE load twice under two names — `historical_extractor`
> and `scripts.historical_extractor` — giving two class objects and two copies of
> module state. These modules lived in `scripts/`, a PEP 420 namespace package with
> no `__init__.py`; `eod/` is a regular package, which removes that trap entirely
> rather than relying on everyone importing consistently.

The order of the steps is the body of `run_eod_tasks` below.
"""

import logging
import os

import pandas as pd

from store import db
from store import thesis_store

logger = logging.getLogger(__name__)

# Relative to the WORKING directory, never to __file__ — see the warning above.
# Kept as a name rather than inlined at the 13 call sites below: one line to
# check instead of thirteen.
_DATA_DIR = "data"


# ---------------------------------------------------------------------------
# THE CLOSE-OF-DAY MARKER — the engine's only memory of "today's run happened".
#
# ⚠ WHY A FILE (2026-11-16). The memory used to be a local variable inside
# engine.main(), reset to nothing on every process start. A restart after the
# close therefore found the window closed, remembered no run, and ran the whole
# post-close cycle and every EOD step again — which happened at 17:18 that day,
# after a rebuild, two hours after the real run. The rule, in the user's words:
# the close-of-day sequence runs ONLY as the one EOD run after that day's close,
# never on a restart, never twice. data/ is bind-mounted into every container,
# so a file there survives restarts, rebuilds and database deletions.
#
# THE MARKER IS WRITTEN WHEN THE RUN IS CLAIMED, BEFORE THE FIRST REQUEST — not
# when it finishes. A run that crashes or is interrupted midway is therefore NOT
# retried that day (the log says so; any replay is the operator's, by hand).
# That is the user's decision: a repeated day is the failure this exists to
# prevent.
#
# Two strict readings, both deliberate: a marker that EXISTS but cannot be read
# counts as CLAIMED (unknown state means do not run), and a claim that cannot be
# written and read back means the run does NOT start (a run whose claim did not
# stick could be repeated after a restart).
#
# Not a database: the monthly reset's glob (data/options_database.db*) must
# never match it — a reset in the evening of a trading day followed by a restart
# must not re-run that day. A past date in the file blocks nothing.
# ---------------------------------------------------------------------------
CLOSE_OF_DAY_MARKER = os.path.join(_DATA_DIR, "eod_last_run.txt")   # one line: YYYY-MM-DD


def close_of_day_claimed(today, marker_path=None) -> bool:
    """
    Has today's close-of-day run already been claimed? True only when the marker
    holds exactly `today`'s ISO date. A missing file is False — a fresh data/
    folder, or the first run ever. Any OTHER read failure is logged at ERROR and
    answered True: unknown state means do not run.

    `marker_path` resolves to CLOSE_OF_DAY_MARKER at CALL time, never as a
    def-time default (the thesis_store.DB_PATH lesson), so tests pass their own.
    """
    path = CLOSE_OF_DAY_MARKER if marker_path is None else marker_path
    try:
        with open(path, encoding='utf-8') as f:
            recorded = f.read().strip()
    except FileNotFoundError:
        return False
    except OSError as err:
        logger.error(f"Close-of-day marker {path} exists but cannot be read ({err}); "
                     f"treating today as already claimed — the run will NOT start")
        return True
    return recorded == today.isoformat()


def claim_close_of_day(today, marker_path=None) -> bool:
    """
    Record that today's close-of-day run is starting. Write, flush, fsync, then
    READ BACK; True only when the file now holds today's date. On any failure
    log at ERROR and return False — the caller must then not run.
    """
    path = CLOSE_OF_DAY_MARKER if marker_path is None else marker_path
    try:
        with open(path, 'w', encoding='utf-8') as f:
            f.write(today.isoformat() + "\n")
            f.flush()
            os.fsync(f.fileno())
        with open(path, encoding='utf-8') as f:
            recorded = f.read().strip()
    except OSError as err:
        logger.error(f"Close-of-day run NOT started: could not record the claim for "
                     f"{today} in {path} ({err})")
        return False
    if recorded != today.isoformat():
        logger.error(f"Close-of-day run NOT started: {path} reads back {recorded!r}, "
                     f"not {today.isoformat()!r}")
        return False
    return True


# ---------------------------------------------------------------------------
# Optional siblings. A missing one degrades that STEP, never the engine.
#
# ⚠ These except ImportError, so a MISTYPED module path here does not crash — it
# silently disables the step and logs one warning. Change a name below and check
# the log, not the exit status.
# ---------------------------------------------------------------------------
try:
    from eod.historical_extractor import HistoricalExtractor
    _HISTORICAL_EXTRACTOR_AVAILABLE = True
except ImportError as e:
    logger.warning(f"historical_extractor not available: {e}")
    _HISTORICAL_EXTRACTOR_AVAILABLE = False

try:
    from eod import backfill_signals as _backfill_module
    _BACKFILL_AVAILABLE = True
except ImportError as e:
    logger.warning(f"backfill_signals not available: {e}")
    _BACKFILL_AVAILABLE = False


def ensure_historical_schema():
    """
    Create historical.db and its schema if absent. Called at STARTUP by
    `engine.main()`, not at EOD.

    `HistoricalExtractor.__init__` runs CREATE TABLE IF NOT EXISTS — a safe no-op
    when the file exists; it never DROPs and never writes data rows. Doing it
    eagerly means `IVCalculator` can never meet a missing `historical.db`
    mid-session.

    Must run AFTER `PersonalDhanClient` has been constructed, because the
    extractor's `__init__` requires `options_database.db` to exist.

    Guarded and non-fatal: a failure here must not stop the engine booting.

    It lives in this module rather than in `engine.py` because it needs the same
    optional import under the same availability flag as the EOD path. A second
    copy of that guard in `engine.py` would be the same fact written twice.
    """
    if not _HISTORICAL_EXTRACTOR_AVAILABLE:
        logger.warning("Skipping historical.db creation — module not available.")
        return
    try:
        HistoricalExtractor()
        logger.info("historical.db ensured at startup")
    except Exception as e:
        logger.error(f"Startup historical.db creation failed: {e}")


def _live_signal_exists(db_path, table, symbol, date_str, expiry=None):
    """Return True if oi_daemon already wrote a signal row for this (symbol, date)."""
    if not os.path.exists(db_path):
        return False
    try:
        # Called once per (symbol, date, expiry) during the EOD backfill loop,
        # so the close must be guaranteed — it used to sit inside the try.
        with db.read_only(db_path, timeout=10.0) as conn:
            if expiry is not None:
                row = conn.execute(
                    f"SELECT 1 FROM {table} "
                    "WHERE underlying_symbol = ? AND expiry = ? AND date(timestamp) = ? LIMIT 1",
                    (symbol, expiry, date_str)
                ).fetchone()
            else:
                row = conn.execute(
                    f"SELECT 1 FROM {table} "
                    "WHERE underlying_symbol = ? AND date(timestamp) = ? LIMIT 1",
                    (symbol, date_str)
                ).fetchone()
        return row is not None
    except Exception:
        return False


def run_eod_tasks(target_date=None):
    """
    Run end-of-day archival tasks: historical extraction + signal backfill.
    Idempotent — safe to call multiple times for the same date.
    """
    from datetime import date as _date
    if target_date is None:
        target_date = _date.today()

    logger.info(f"EOD tasks starting for {target_date}")

    if _HISTORICAL_EXTRACTOR_AVAILABLE:
        try:
            extractor = HistoricalExtractor()
            extractor.extract_today()
            logger.info("Historical extraction complete.")
        except Exception as e:
            logger.error(f"Historical extraction failed: {e}")
    else:
        logger.warning("Skipping historical extraction — module not available.")

    # Close every still-open thesis whose contract has expired, reason 'expired'
    # (2026-11-14). theses.db is retained across the monthly roll now, so a
    # story on a dead contract would otherwise stay live for ever — counted by
    # the Scores table's Status column and carried in the alerter's open map.
    # `target_date` is the day being closed; an expiry equal to it is still
    # live until 15:30 and is left alone, exactly as the rank coordinate does.
    try:
        from datetime import datetime as _dt
        expired = thesis_store.close_expired(
            str(target_date), _dt.now().isoformat(),
            os.path.join(_DATA_DIR, "theses.db"))
        if expired:
            logger.info(f"Closed {expired} theses on expired contracts.")
    except Exception as e:
        logger.error(f"Closing expired theses failed: {e}")

    if _BACKFILL_AVAILABLE:
        try:
            historical_db = os.path.join(_DATA_DIR, "historical.db")
            source_db = os.path.join(_DATA_DIR, "options_database.db")
            gex_signals_db = os.path.join(_DATA_DIR, "gex_signals.db")
            iv_signals_db = os.path.join(_DATA_DIR, "iv_signals.db")
            date_str = str(target_date)

            work = _backfill_module.get_work_list(historical_db, date_filter=date_str)
            if len(work) == 0:
                logger.info(f"No snapshots found in historical.db for {date_str} — nothing to backfill.")
            else:
                from calc.gex_calculator import GEXCalculator
                from calc.iv_calculator import IVCalculator
                gex_calc = GEXCalculator(source_db=source_db, gex_signals_db=gex_signals_db)
                iv_calc = IVCalculator(source_db=source_db, iv_signals_db=iv_signals_db,
                                       historical_db=historical_db)
                # Pre-compute per-DB skip sets: (symbol, date) where live data exists
                skip_gex     = set()
                skip_iv      = set()
                seen = set()
                for _, chk in work.iterrows():
                    key = (chk['underlying_symbol'], chk['date'])
                    if key in seen:
                        continue
                    seen.add(key)
                    sym, dt = chk['underlying_symbol'], chk['date']
                    front_expiry = sorted(
                        work[(work['underlying_symbol'] == sym) &
                             (work['date'] == dt)]['expiry'].tolist()
                    )[0]
                    if _live_signal_exists(gex_signals_db, 'gex_signals', sym, dt, expiry=front_expiry):
                        skip_gex.add(key)
                    if _live_signal_exists(iv_signals_db, 'iv_signals', sym, dt):
                        skip_iv.add(key)

                processed = 0
                errors = 0
                iv_groups = {}  # {(symbol, date): [DataFrame, ...]} for CM grouping

                for _, row in work.iterrows():
                    symbol = row['underlying_symbol']
                    date = row['date']
                    expiry = row['expiry']
                    key = (symbol, date)
                    run_gex     = key not in skip_gex
                    run_iv      = key not in skip_iv
                    if not run_gex and not run_iv:
                        logger.debug(f"Gap-fill skip: {symbol} {date} — live data exists for all signals")
                        continue
                    try:
                        snapshot = _backfill_module.load_snapshot(historical_db, symbol, date, expiry)
                        if snapshot is None or len(snapshot) == 0:
                            continue
                        if run_gex:
                            gex_calc.process_live_snapshot(symbol, expiry, snapshot=snapshot)
                        if run_iv:
                            snap_iv = snapshot.copy()
                            snap_iv['expiry'] = expiry
                            iv_groups.setdefault(key, []).append(snap_iv)
                        processed += 1
                    except Exception as row_err:
                        errors += 1
                        logger.error(f"Backfill error for {symbol} {date} {expiry}: {row_err}")

                for (sym, dt), frames in iv_groups.items():
                    try:
                        iv_combined = pd.concat(frames, ignore_index=True)
                        iv_calc.process_live_snapshot(sym, '', snapshot=iv_combined)
                    except Exception as iv_err:
                        errors += 1
                        logger.error(f"IV backfill error for {sym} {dt}: {iv_err}")

                logger.info(f"Signals backfill complete: {processed} processed, {errors} errors.")
        except Exception as e:
            logger.error(f"Signals backfill failed: {e}")
    else:
        logger.warning("Skipping signals backfill — module not available.")

    # Prune options_database.db to the last 5 trading days with data.
    # options_data and oi_ratios: live scoring reads only the current + previous
    # snapshot pair. Everything older than 5 trading days serves no automated
    # purpose.
    try:
        _src_db = os.path.join(_DATA_DIR, "options_database.db")
        if os.path.exists(_src_db):
            # db.read_write CLOSES on exit; sqlite3's own `with` block does not,
            # which is what this used to be. The explicit commit below means the
            # lost implicit commit changes nothing.
            with db.read_write(_src_db) as _conn:
                # Cutoff = oldest of the 5 most recent calendar days that have data
                _cutoff_row = _conn.execute("""
                    SELECT MIN(dt) FROM (
                        SELECT date(timestamp) AS dt
                        FROM options_data
                        GROUP BY dt
                        ORDER BY dt DESC
                        LIMIT 5
                    )
                """).fetchone()
                _cutoff = _cutoff_row[0] if _cutoff_row and _cutoff_row[0] else None
                if _cutoff:
                    _od_rows = _conn.execute(
                        "DELETE FROM options_data WHERE date(timestamp) < ?", (_cutoff,)
                    ).rowcount
                    _or_rows = _conn.execute(
                        "DELETE FROM oi_ratios WHERE date(timestamp) < ?", (_cutoff,)
                    ).rowcount
                    _conn.commit()
                    _conn.execute("VACUUM")
                    logger.info(
                        f"Options DB prune: cutoff {_cutoff} — "
                        f"options_data {_od_rows} rows, oi_ratios {_or_rows} rows deleted."
                    )
    except Exception as e:
        logger.error(f"Options DB prune failed: {e}")

    # Cleanup: prune the two signal databases, and — since 2026-11-14 — the
    # three the monthly nuke used to delete outright. The retentions DIFFER —
    # IV 253, GEX 90 (the function default), and scores / theses / alerts 90.
    try:
        from eod.cleanup_signal_history import (
            cleanup_iv_signals, cleanup_gex_signals,
            cleanup_component_scores, cleanup_theses, cleanup_alerts,
        )
        iv_signals_db = os.path.join(_DATA_DIR, "iv_signals.db")
        gex_signals_db = os.path.join(_DATA_DIR, "gex_signals.db")
        historical_db = os.path.join(_DATA_DIR, "historical.db")
        scores_db = os.path.join(_DATA_DIR, "component_scores.db")
        theses_db = os.path.join(_DATA_DIR, "theses.db")
        alerts_db = os.path.join(_DATA_DIR, "alerts_oi.db")
        # 253 = the 252-day max cascade tier + 1 buffer day, so the longest tier always
        # has a full window without clipping at the boundary.
        #
        # The tier set is analytics.zscore.LOOKBACK_TIERS = (252, 180, 90, 22).
        # Extending it raises this to (new_max_tier + 1). LOWERING this below 253
        # silently kills the 252d and 180d tiers — they just return NULL, which is
        # indistinguishable from the normal cold-start state, so nothing looks wrong.
        #
        # ⚠ These are DEPTHS OF HISTORY, not the CM tenor and not RV windows. The
        # tenor moved 22 -> 25 in 2026-08 and this number did not move with it,
        # correctly: retention is about how many daily observations the longest
        # lookback needs, which has nothing to do with the option tenor.
        #
        # Corrected 2026-08-06: this said "the 90d/50d/22d cascade tiers" and "extended
        # beyond 90d". There has never been a 50d tier, and the max is 252d, not 90d —
        # so the note read as though 253 were roughly 3x more retention than needed.
        iv_rows = cleanup_iv_signals(iv_signals_db, historical_db, retention_trading_days=253)
        # GEX takes the function's 90-day default — deliberately shorter; gamma metrics
        # carry no multi-tier cascade to starve.
        gex_rows = cleanup_gex_signals(gex_signals_db, historical_db)
        # 90 trading days ≈ four contract cycles: enough for every dashboard
        # history surface (decided 2026-11-14). These three were wiped at the roll
        # by the nuke scripts until then; the scripts now leave them alone.
        score_rows = cleanup_component_scores(scores_db, historical_db, retention_trading_days=90)
        thesis_rows = cleanup_theses(theses_db, historical_db, retention_trading_days=90)
        alert_rows = cleanup_alerts(alerts_db, historical_db, retention_trading_days=90)
        if any((iv_rows, gex_rows, score_rows, thesis_rows, alert_rows)):
            logger.info(
                f"Signal cleanup: IV={iv_rows} rows pruned, "
                f"GEX={gex_rows} rows pruned, "
                f"scores={score_rows}, theses={thesis_rows}, alerts={alert_rows}."
            )
    except Exception as e:
        logger.error(f"Signal cleanup failed: {e}")

    # Renew Dhan access token and write new value to .env for next-day cold start.
    # Runs unconditionally — independent of upstream EOD success/failure.
    try:
        # tools/, not eod/ — the two double-click launchers run this by hand too.
        # It is still step 7 of this sequence, unconditionally.
        from tools.renew_token import renew_token as _renew_dhan_token
        new_tok = _renew_dhan_token()
        if new_tok:
            logger.info("EOD: Dhan access token renewed and written to .env")
        else:
            logger.warning(
                "EOD: Dhan token renewal returned no token — manual renewal needed before next session"
            )
    except Exception as e:
        logger.error(f"EOD: Dhan token renewal failed: {e}")

    logger.info("EOD tasks finished.")
