#!/usr/bin/env python3
"""Healthcheck for hit-trigger container: verifies the daemon log is being written."""
import sys
import os
from datetime import datetime

from _probe import should_be_working

LOG_FILE = 'data/logs/hit_trigger.log'
STALE_THRESHOLD_MINUTES = 10


def main():
    if not os.path.exists(LOG_FILE):
        print(f"Log file not found: {LOG_FILE}", file=sys.stderr)
        # Not a fatal error — may not have started logging yet
        sys.exit(0)

    try:
        mtime = os.path.getmtime(LOG_FILE)
        age_minutes = (datetime.now().timestamp() - mtime) / 60

        # During market hours the daemon reloads critical levels (and logs it)
        # roughly every ~12s, so a stale log means the daemon has stalled.
        if should_be_working() and age_minutes > STALE_THRESHOLD_MINUTES:
            print(f"Log stale: {age_minutes:.1f} min ago", file=sys.stderr)
            sys.exit(1)

        print(f"OK: log updated {age_minutes:.1f} min ago")
        sys.exit(0)

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
