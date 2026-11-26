"""
Backfill GEX/IV tables from historical snapshots

Replays daily_snapshots from historical.db through the GEX and IV calculators
to rebuild signal tables. Supports selective target flags for independent
pipeline runs and rebuilds.

Read: historical.db (daily_snapshots, read-only)
Write: data/iv_signals.db (IV signals — via IVCalculator)
Write: data/gex_signals.db (GEX signals — via GEXCalculator)

Usage — run from the repository root:
    python -m eod.backfill_signals                          # backfill all (IV + GEX)
    python -m eod.backfill_signals --iv-only                # IV signals only
    python -m eod.backfill_signals --gex-only               # GEX signals only
    python -m eod.backfill_signals --rebuild                # drop tables first, then backfill
    python -m eod.backfill_signals --iv-only --rebuild      # rebuild IV only
    python -m eod.backfill_signals --date 2026-02-10        # specific date only
    python -m eod.backfill_signals --dry-run                # show work list only
"""

import sqlite3
import pandas as pd
import logging
import os
import sys
import argparse

# Project root: one level up from eod/. Needed both when imported (as
# eod.backfill_signals) and when run directly, where sys.path[0] is eod/.
# Unaffected by the move — this file sat one level down in scripts/ too.
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from store import db
from calc.gex_calculator import GEXCalculator
from calc.iv_calculator import IVCalculator
# PACKAGE-STYLE, not the bare `from historical_extractor import ...` this used to
# be. eod/eod.py imports eod.historical_extractor; a bare name here would load THE
# SAME FILE A SECOND TIME under a different module name, giving two
# HistoricalExtractor classes and two copies of module state. eod/ is a REGULAR
# package, so that trap is structural now rather than a convention everyone has to
# follow — it was scripts/, a PEP 420 namespace package, until 2026-08-28.
from eod.historical_extractor import HistoricalExtractor

logger = logging.getLogger(__name__)


def get_work_list(historical_db: str, date_filter: str = None) -> pd.DataFrame:
    """
    Get distinct (underlying_symbol, date, expiry) combos from daily_snapshots
    where expiry > date (only future expiries), ordered chronologically.
    """
    with db.read_only(historical_db) as conn:
        query = (
            "SELECT DISTINCT underlying_symbol, date, expiry "
            "FROM daily_snapshots "
            "WHERE expiry > date "
        )
        params = []
        if date_filter:
            query += "AND date = ? "
            params.append(date_filter)
        query += "ORDER BY date ASC, underlying_symbol ASC, expiry ASC"

        df = pd.read_sql_query(query, conn, params=params)

    return df


def load_snapshot(historical_db: str, underlying_symbol: str,
                  date: str, expiry: str) -> pd.DataFrame:
    """
    Load a single snapshot DataFrame from daily_snapshots matching
    the columns that GEX/IV calculators expect.

    ⚠ bid_price and ask_price are REQUIRED, not optional. daily_snapshots has
    carried both since it was created, but this SELECT omitted them — so a
    backfilled row would fall back to last_price while a live row used the mid,
    putting two different measurements into one z-history.
    """
    with db.read_only(historical_db) as conn:
        df = pd.read_sql_query(
            "SELECT date, timestamp, strike, option_type, last_price, "
            "       bid_price, ask_price, "
            "       volume, oi, daily_oi_change, iv, gamma, underlying_price "
            "FROM daily_snapshots "
            "WHERE underlying_symbol = ? AND date = ? AND expiry = ? "
            "ORDER BY strike ASC",
            conn,
            params=[underlying_symbol, date, expiry]
        )

    return df


def determine_targets(args) -> set:
    """Determine which pipelines to run based on CLI flags."""
    if args.iv_only:
        return {'iv'}
    elif args.gex_only:
        return {'gex'}
    else:
        return {'iv', 'gex'}


def main():
    parser = argparse.ArgumentParser(
        description='Backfill GEX/IV signal tables from historical snapshots'
    )
    parser.add_argument('--date', default=None,
                        help='Specific date to backfill (e.g., 2026-02-10)')
    parser.add_argument('--dry-run', action='store_true',
                        help='Show work list without writing')
    parser.add_argument('--historical-db', default=None,
                        help='Path to historical.db')
    parser.add_argument('--source-db', default=None,
                        help='Path to options_database.db (for calculator init)')
    parser.add_argument('--gex-signals-db', default=None,
                        help='Path to gex_signals.db (GEX target)')
    parser.add_argument('--iv-signals-db', default=None,
                        help='Path to iv_signals.db (IV target)')

    target_group = parser.add_mutually_exclusive_group()
    target_group.add_argument('--iv-only', action='store_true',
                              help='Run IV pipeline only')
    target_group.add_argument('--gex-only', action='store_true',
                              help='Run GEX pipeline only')

    parser.add_argument('--rebuild', action='store_true',
                        help='Drop target tables before backfilling')
    args = parser.parse_args()

    historical_db = args.historical_db or os.path.join(PROJECT_ROOT, "data", "historical.db")
    source_db = args.source_db or os.path.join(PROJECT_ROOT, "data", "options_database.db")
    gex_signals_db = args.gex_signals_db or os.path.join(PROJECT_ROOT, "data", "gex_signals.db")
    iv_signals_db = args.iv_signals_db or os.path.join(PROJECT_ROOT, "data", "iv_signals.db")

    targets = determine_targets(args)

    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s'
    )

    print(f"Targets: {', '.join(sorted(targets))}")
    if args.rebuild:
        print("Mode: REBUILD (drop tables first)")

    # If historical.db doesn't exist, bootstrap it from options_database.db
    if not os.path.exists(historical_db):
        print(f"Historical database not found: {historical_db}")
        print("Bootstrapping historical.db via HistoricalExtractor...")
        extractor = HistoricalExtractor(source_db=source_db, historical_db=historical_db)
        extractor.extract_all()
        print("Historical extraction complete.")

    # Get work list
    work = get_work_list(historical_db, date_filter=args.date)

    if len(work) == 0:
        print("No snapshots found to backfill.")
        sys.exit(0)

    unique_dates = work['date'].nunique()
    unique_assets = work['underlying_symbol'].nunique()
    print(f"Backfill work list: {len(work)} (symbol, date, expiry) combos")
    print(f"  Dates: {unique_dates} ({work['date'].min()} to {work['date'].max()})")
    print(f"  Assets: {unique_assets}")

    if args.dry_run:
        print(f"\n{'Date':<14} {'Symbol':<30} {'Expiry':<14}")
        print("-" * 60)
        for _, row in work.iterrows():
            print(f"{row['date']:<14} {row['underlying_symbol']:<30} {row['expiry']:<14}")
        print(f"\nDry run complete. {len(work)} snapshots would be processed.")
        return

    # Validate source DB for calculator init
    if not os.path.exists(source_db):
        print(f"ERROR: Source database not found: {source_db}")
        print("  Calculators need options_database.db to exist for initialization.")
        print("  The daemon creates it on startup — run the daemon first, or pass --source-db.")
        sys.exit(1)

    # Initialize only the calculators we need
    gex_calc = None
    iv_calc = None

    if 'gex' in targets:
        gex_calc = GEXCalculator(source_db=source_db, gex_signals_db=gex_signals_db)
        if args.rebuild:
            print("Dropping gex_signals table...")
            with db.read_write(gex_signals_db) as conn:
                conn.execute("DROP TABLE IF EXISTS gex_signals")
                conn.commit()
            gex_calc._initialized = False

    if 'iv' in targets:
        iv_calc = IVCalculator(source_db=source_db, iv_signals_db=iv_signals_db,
                               historical_db=historical_db)
        if args.rebuild:
            print("Dropping iv_signals table...")
            with db.read_write(iv_signals_db) as conn:
                conn.execute("DROP TABLE IF EXISTS iv_signals")
                conn.commit()
            iv_calc._initialized = False

    # Process per (symbol, date), batching all future expiries together for GEX.
    processed = 0
    errors = 0
    current_date = None

    pairs = work[['underlying_symbol', 'date']].drop_duplicates().sort_values(
        ['date', 'underlying_symbol']).reset_index(drop=True)

    for _, pair in pairs.iterrows():
        symbol = pair['underlying_symbol']
        date = pair['date']

        if date != current_date:
            if current_date is not None:
                print(f"  Completed date {current_date}")
            current_date = date
            date_count = len(pairs[pairs['date'] == date])
            print(f"Processing {date} ({date_count} (symbol, date) groups)...")

        future_expiries = sorted(
            work[(work['underlying_symbol'] == symbol) & (work['date'] == date)]['expiry'].tolist()
        )
        if not future_expiries:
            continue

        try:
            frames = []
            for exp in future_expiries:
                df = load_snapshot(historical_db, symbol, date, exp)
                if df is None or len(df) == 0:
                    continue
                df['expiry'] = exp
                frames.append(df)

            if not frames:
                logger.warning(f"Empty snapshots for {symbol} {date}")
                continue

            combined = pd.concat(frames, ignore_index=True)

            front_expiry = future_expiries[0]

            # GEX: the FRONT expiry's frame only. GEX is front-month only since
            # 2026-11-16 and its pipeline REFUSES a frame carrying two expiries,
            # so the replay must agree with the live definition here.
            if gex_calc:
                front_frame = combined[combined['expiry'] == front_expiry]
                if len(front_frame) > 0:
                    gex_calc.process_live_snapshot(symbol, front_expiry, snapshot=front_frame)

            # IV: all expiries combined (CM backfill bypass triggers on 'expiry' column)

            if iv_calc:
                if len(combined) > 0:
                    iv_calc.process_live_snapshot(symbol, '', snapshot=combined)

            processed += 1

        except Exception as e:
            errors += 1
            logger.error(f"Error processing {symbol} {date}: {e}")

    if current_date is not None:
        print(f"  Completed date {current_date}")

    print(f"\nBackfill complete: {processed} processed, {errors} errors")


if __name__ == "__main__":
    main()
