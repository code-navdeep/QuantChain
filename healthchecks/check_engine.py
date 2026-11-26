#!/usr/bin/env python3
"""Healthcheck for engine container: verifies recent successful collection."""
import sqlite3
import sys
import os
from datetime import datetime, timedelta

from _probe import should_be_working

DB_PATH = os.environ.get('DB_PATH', 'data/options_database.db')
STALE_THRESHOLD_MINUTES = 60


def main():
    if not os.path.exists(DB_PATH):
        print(f"DB not found: {DB_PATH}", file=sys.stderr)
        sys.exit(1)

    try:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5.0)
        cursor = conn.execute("""
            SELECT MAX(timestamp) FROM collection_status WHERE status = 'success'
        """)
        row = cursor.fetchone()
        conn.close()

        if not row or not row[0]:
            print("No successful collections found", file=sys.stderr)
            sys.exit(1)

        last_success = datetime.fromisoformat(row[0])
        age_minutes = (datetime.now() - last_success).total_seconds() / 60

        # Only fail when the engine should actually be collecting — the same
        # question it gates its own loop on, so the two cannot disagree.
        if should_be_working() and age_minutes > STALE_THRESHOLD_MINUTES:
            print(f"Last success {age_minutes:.1f} min ago (threshold: {STALE_THRESHOLD_MINUTES})", file=sys.stderr)
            sys.exit(1)

        print(f"OK: last success {age_minutes:.1f} min ago")
        sys.exit(0)

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
