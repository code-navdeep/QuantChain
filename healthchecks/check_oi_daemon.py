#!/usr/bin/env python3
"""Healthcheck for oi-daemon container: verifies recent score calculation."""
import sqlite3
import sys
import os
from datetime import datetime

from _probe import should_be_working

SCORES_DB = 'data/component_scores.db'
STALE_THRESHOLD_MINUTES = 30


def main():
    if not os.path.exists(SCORES_DB):
        print(f"Scores DB not found: {SCORES_DB}", file=sys.stderr)
        sys.exit(1)

    try:
        conn = sqlite3.connect(f"file:{SCORES_DB}?mode=ro", uri=True, timeout=5.0)
        cursor = conn.execute("SELECT MAX(timestamp) FROM component_scores")
        row = cursor.fetchone()
        conn.close()

        if not row or not row[0]:
            print("No scores found", file=sys.stderr)
            sys.exit(1)

        last_score = datetime.fromisoformat(row[0])
        age_minutes = (datetime.now() - last_score).total_seconds() / 60

        if should_be_working() and age_minutes > STALE_THRESHOLD_MINUTES:
            print(f"Scores stale: {age_minutes:.1f} min ago", file=sys.stderr)
            sys.exit(1)

        print(f"OK: last score {age_minutes:.1f} min ago")
        sys.exit(0)

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
