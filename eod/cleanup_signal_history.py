"""
Signal History Cleanup Script

Removes IV and GEX signal data — and, since 2026-11-14, component
scores, closed theses (with their shifts) and alerts — older than N trading days.
Trading days are derived from historical.db (data-driven, no external holiday calendar).

Can be run standalone or imported by eod/eod.py for 15:30 EOD automation.

Usage — run from the repository root:
    python -m eod.cleanup_signal_history
    python -m eod.cleanup_signal_history --retention-days 90
    python -m eod.cleanup_signal_history --iv-signals-db data/iv_signals.db
    python -m eod.cleanup_signal_history --gex-signals-db data/gex_signals.db
    python -m eod.cleanup_signal_history --scores-db data/component_scores.db
    python -m eod.cleanup_signal_history --theses-db data/theses.db
    python -m eod.cleanup_signal_history --alerts-db data/alerts_oi.db
"""

import sqlite3
import argparse
import logging
import os
import sys

# This script had no sys.path setup, so it could not import anything from the
# project root. Same pattern as eod/backfill_signals.py. Unaffected by the move
# out of scripts/ — this file sat one level down there too.
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from store import db  # noqa: E402

logger = logging.getLogger(__name__)


def get_trading_day_cutoff(historical_db: str, retention_trading_days: int = 90) -> str:
    """
    Count retention_trading_days backwards from the most recent date in historical.db.
    Returns the cutoff date string (YYYY-MM-DD). Data older than this should be pruned.

    Trading days are derived from distinct dates in historical.db — no external
    holiday calendar needed. Days with data = trading days.
    """
    with db.read_only(historical_db, timeout=10.0) as conn:
        cursor = conn.execute(
            "SELECT DISTINCT date FROM daily_snapshots ORDER BY date DESC"
        )
        dates = [row[0] for row in cursor.fetchall()]

    if len(dates) <= retention_trading_days:
        return None  # Not enough history to prune anything

    return dates[retention_trading_days - 1]  # 0-indexed: the Nth most recent day


def cleanup_iv_signals(iv_signals_db: str, historical_db: str,
                       retention_trading_days: int = 90) -> int:
    """
    Delete iv_signals rows older than retention_trading_days trading days.
    Returns the number of rows deleted.
    """
    if not os.path.exists(iv_signals_db):
        logger.info(f"IV signals database not found: {iv_signals_db} — nothing to clean")
        return 0

    if not os.path.exists(historical_db):
        logger.warning(f"Historical database not found: {historical_db} — cannot determine trading days")
        return 0

    cutoff_date = get_trading_day_cutoff(historical_db, retention_trading_days)
    if cutoff_date is None:
        logger.info(
            f"Not enough trading days in historical.db to prune "
            f"(need >{retention_trading_days}, have fewer)"
        )
        return 0

    with db.read_write(iv_signals_db) as conn:
        cursor = conn.execute(
            "DELETE FROM iv_signals WHERE date(timestamp) < ?",
            (cutoff_date,)
        )
        rows_deleted = cursor.rowcount
        conn.commit()

        if rows_deleted > 0:
            conn.execute("VACUUM")
            logger.info(
                f"IV signals cleanup: {rows_deleted} rows deleted "
                f"(cutoff: {cutoff_date}, retention: {retention_trading_days} trading days)"
            )
        else:
            logger.info(f"IV signals cleanup: no rows older than {cutoff_date}")

    return rows_deleted


def cleanup_gex_signals(gex_signals_db: str, historical_db: str,
                        retention_trading_days: int = 90) -> int:
    """
    Delete gex_signals rows older than retention_trading_days trading days.
    Returns the number of rows deleted.
    """
    if not os.path.exists(gex_signals_db):
        logger.info(f"GEX signals database not found: {gex_signals_db} — nothing to clean")
        return 0

    if not os.path.exists(historical_db):
        logger.warning(f"Historical database not found: {historical_db} — cannot determine trading days")
        return 0

    cutoff_date = get_trading_day_cutoff(historical_db, retention_trading_days)
    if cutoff_date is None:
        logger.info(
            f"Not enough trading days in historical.db to prune "
            f"(need >{retention_trading_days}, have fewer)"
        )
        return 0

    with db.read_write(gex_signals_db) as conn:
        cursor = conn.execute(
            "DELETE FROM gex_signals WHERE date(timestamp) < ?",
            (cutoff_date,)
        )
        rows_deleted = cursor.rowcount
        conn.commit()

        if rows_deleted > 0:
            conn.execute("VACUUM")
            logger.info(
                f"GEX signals cleanup: {rows_deleted} rows deleted "
                f"(cutoff: {cutoff_date}, retention: {retention_trading_days} trading days)"
            )
        else:
            logger.info(f"GEX signals cleanup: no rows older than {cutoff_date}")

    return rows_deleted


def cleanup_component_scores(scores_db: str, historical_db: str,
                             retention_trading_days: int = 90) -> int:
    """
    Delete component_scores rows older than retention_trading_days trading days
    (2026-11-14). The monthly nuke used to delete the whole file; a dated prune
    keeps ~4 cycles for the dashboard's history surfaces.
    Returns the number of rows deleted.
    """
    if not os.path.exists(scores_db):
        logger.info(f"Scores database not found: {scores_db} — nothing to clean")
        return 0

    if not os.path.exists(historical_db):
        logger.warning(f"Historical database not found: {historical_db} — cannot determine trading days")
        return 0

    cutoff_date = get_trading_day_cutoff(historical_db, retention_trading_days)
    if cutoff_date is None:
        logger.info(
            f"Not enough trading days in historical.db to prune "
            f"(need >{retention_trading_days}, have fewer)"
        )
        return 0

    with db.read_write(scores_db) as conn:
        cursor = conn.execute(
            "DELETE FROM component_scores WHERE date(timestamp) < ?",
            (cutoff_date,)
        )
        rows_deleted = cursor.rowcount
        conn.commit()

        if rows_deleted > 0:
            conn.execute("VACUUM")
            logger.info(
                f"Component scores cleanup: {rows_deleted} rows deleted "
                f"(cutoff: {cutoff_date}, retention: {retention_trading_days} trading days)"
            )
        else:
            logger.info(f"Component scores cleanup: no rows older than {cutoff_date}")

    return rows_deleted


def cleanup_theses(theses_db: str, historical_db: str,
                   retention_trading_days: int = 90) -> int:
    """
    Delete CLOSED theses whose closed_at is older than retention_trading_days
    trading days, and their shifts (2026-11-14). Returns the number of theses
    deleted.

    An OPEN thesis is never deleted, however old: it is a live story, and the
    alerter's open map and the Scores table's Status column read it. The EOD
    sequence closes theses on expired contracts (`thesis_store.close_expired`)
    BEFORE this runs, so a story left open only by its contract dying is closed
    first and pruned 90 trading days later like any other.

    Shifts go with their thesis, in the same transaction: a shift row whose
    thesis is gone would be an orphan nothing can join to.
    """
    if not os.path.exists(theses_db):
        logger.info(f"Theses database not found: {theses_db} — nothing to clean")
        return 0

    if not os.path.exists(historical_db):
        logger.warning(f"Historical database not found: {historical_db} — cannot determine trading days")
        return 0

    cutoff_date = get_trading_day_cutoff(historical_db, retention_trading_days)
    if cutoff_date is None:
        logger.info(
            f"Not enough trading days in historical.db to prune "
            f"(need >{retention_trading_days}, have fewer)"
        )
        return 0

    with db.read_write(theses_db) as conn:
        shifts = conn.execute(
            "DELETE FROM shifts WHERE thesis_id IN ("
            "  SELECT id FROM theses WHERE closed_at IS NOT NULL AND date(closed_at) < ?)",
            (cutoff_date,)
        ).rowcount
        cursor = conn.execute(
            "DELETE FROM theses WHERE closed_at IS NOT NULL AND date(closed_at) < ?",
            (cutoff_date,)
        )
        rows_deleted = cursor.rowcount
        conn.commit()

        if rows_deleted > 0:
            conn.execute("VACUUM")
            logger.info(
                f"Theses cleanup: {rows_deleted} closed theses and {shifts} shifts deleted "
                f"(cutoff: {cutoff_date}, retention: {retention_trading_days} trading days)"
            )
        else:
            logger.info(f"Theses cleanup: no closed theses older than {cutoff_date}")

    return rows_deleted


def cleanup_alerts(alerts_db: str, historical_db: str,
                   retention_trading_days: int = 90) -> int:
    """
    Delete alerts rows older than retention_trading_days trading days
    (2026-11-14). The dedup key is date-scoped, so pruning old rows can never
    re-arm a current alert. Returns the number of rows deleted.
    """
    if not os.path.exists(alerts_db):
        logger.info(f"Alerts database not found: {alerts_db} — nothing to clean")
        return 0

    if not os.path.exists(historical_db):
        logger.warning(f"Historical database not found: {historical_db} — cannot determine trading days")
        return 0

    cutoff_date = get_trading_day_cutoff(historical_db, retention_trading_days)
    if cutoff_date is None:
        logger.info(
            f"Not enough trading days in historical.db to prune "
            f"(need >{retention_trading_days}, have fewer)"
        )
        return 0

    with db.read_write(alerts_db) as conn:
        cursor = conn.execute(
            "DELETE FROM alerts WHERE date(timestamp) < ?",
            (cutoff_date,)
        )
        rows_deleted = cursor.rowcount
        conn.commit()

        if rows_deleted > 0:
            conn.execute("VACUUM")
            logger.info(
                f"Alerts cleanup: {rows_deleted} rows deleted "
                f"(cutoff: {cutoff_date}, retention: {retention_trading_days} trading days)"
            )
        else:
            logger.info(f"Alerts cleanup: no rows older than {cutoff_date}")

    return rows_deleted


def main():
    parser = argparse.ArgumentParser(description="Clean up old signal history")
    parser.add_argument('--iv-signals-db', default='data/iv_signals.db',
                        help='Path to iv_signals.db')
    parser.add_argument('--gex-signals-db', default='data/gex_signals.db',
                        help='Path to gex_signals.db')
    parser.add_argument('--scores-db', default='data/component_scores.db',
                        help='Path to component_scores.db')
    parser.add_argument('--theses-db', default='data/theses.db',
                        help='Path to theses.db')
    parser.add_argument('--alerts-db', default='data/alerts_oi.db',
                        help='Path to alerts_oi.db')
    parser.add_argument('--historical-db', default='data/historical.db',
                        help='Path to historical.db (for trading day derivation)')
    parser.add_argument('--retention-days', type=int, default=90,
                        help='Number of trading days to retain (default: 90)')
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

    iv_rows = cleanup_iv_signals(args.iv_signals_db, args.historical_db, args.retention_days)
    gex_rows = cleanup_gex_signals(args.gex_signals_db, args.historical_db, args.retention_days)
    score_rows = cleanup_component_scores(args.scores_db, args.historical_db, args.retention_days)
    thesis_rows = cleanup_theses(args.theses_db, args.historical_db, args.retention_days)
    alert_rows = cleanup_alerts(args.alerts_db, args.historical_db, args.retention_days)
    print(f"Cleanup complete: {iv_rows} IV, {gex_rows} GEX, "
          f"{score_rows} score, {thesis_rows} thesis, {alert_rows} alert rows deleted")


if __name__ == '__main__':
    main()
