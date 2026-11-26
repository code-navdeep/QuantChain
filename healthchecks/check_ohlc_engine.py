#!/usr/bin/env python3
"""Healthcheck for ohlc-engine container: verifies log file is being written."""
import sys
import os
from datetime import datetime

from _probe import should_be_working

LOG_FILE = 'data/logs/ohlc_engine.log'
STALE_THRESHOLD_SECONDS = 60


def main():
    if not os.path.exists(LOG_FILE):
        print(f"Log file not found: {LOG_FILE}", file=sys.stderr)
        # Not a fatal error — may not have started logging yet
        sys.exit(0)

    try:
        mtime = os.path.getmtime(LOG_FILE)
        age_seconds = (datetime.now().timestamp() - mtime)

        if should_be_working() and age_seconds > STALE_THRESHOLD_SECONDS:
            print(f"Log stale: {age_seconds:.0f}s ago", file=sys.stderr)
            sys.exit(1)

        print(f"OK: log updated {age_seconds:.0f}s ago")
        sys.exit(0)

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
