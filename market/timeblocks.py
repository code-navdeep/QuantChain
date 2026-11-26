"""
Time blocks — the single definition of "which 15-minute block is this".

Split out of `utils.py` on 2026-08-28, which held this, the strike-position
convention and a display formatter under one name meaning "list". Nothing here
changed.

# ============================================================================
# THE CONVENTION: blocks 1–25, hard-gated to the session.
# ============================================================================
#
#   block  1   09:15:00 – 09:29:59
#   block  2   09:30:00 – 09:44:59
#   ...
#   block 25   15:15:00 – 15:29:59
#
# Anything before 09:15:00 and anything from 15:30:00 onward is REJECTED —
# not clipped, not merged, not stored. `time_block` returns None and the caller
# drops the row. There is no block 0 and no block 26.
#
# The scorer uses it as its session gate: a snapshot outside the session is not
# scored at all (calc/oi.py, _calculate_snapshot_scores).
"""

from datetime import datetime
from typing import Optional


# ---------------------------------------------------------------------------
# ⚠ DO NOT CLIP
# ---------------------------------------------------------------------------
# Clamping out-of-session times into the edge blocks — max(0, min(24, ...)) or
# .clip(0, 24) — does not discard a row, it MERGES it: a 15:30:08 snapshot would
# become the last block and be scored as an in-session reading. Returning None
# is the contract; the caller decides what rejection means for it.
# ---------------------------------------------------------------------------

SESSION_OPEN_MINUTE = 555     # 09:15:00 — 9*60 + 15
SESSION_LAST_MINUTE = 929     # 15:29:59 — 15*60 + 29;  15:30:00 is OUT
TIME_BLOCK_MINUTES = 15
TIME_BLOCK_COUNT = 25         # blocks 1..25


def time_block(timestamp: str) -> Optional[int]:
    """
    The 15-minute block of an ISO timestamp: 1–25, or None if out of session.

    None means REJECT — the caller must drop the row, not substitute a block.
    Seconds are irrelevant: only the hour and minute are read, so 09:29:59 is
    block 1 and 15:30:00 is None.
    """
    dt = datetime.fromisoformat(timestamp)
    minute = dt.hour * 60 + dt.minute
    if not (SESSION_OPEN_MINUTE <= minute <= SESSION_LAST_MINUTE):
        return None
    return (minute - SESSION_OPEN_MINUTE) // TIME_BLOCK_MINUTES + 1


def sql_minute_of_day(ts_col: str = 'timestamp') -> str:
    """Minute-of-day as a SQL expression. Seconds are dropped, as in `time_block`."""
    return (f"(CAST(strftime('%H', {ts_col}) AS INTEGER) * 60 "
            f"+ CAST(strftime('%M', {ts_col}) AS INTEGER))")


def sql_from_open_gate(ts_col: str = 'timestamp') -> str:
    """
    SQL predicate: this row is stamped at or after the 09:15:00 open — a FLOOR with
    no ceiling, so a post-close row passes.

    For the archiver (`eod/historical_extractor.py`), and for nothing that computes
    a block. Since 2026-11-16 the engine fetches every asset's back expiries ONCE a
    day, after the close, and those rows — stamped ~15:30 to ~15:52 — are the IV
    layer's daily observation and the day's last snapshot of each expiry. The
    archiver must keep them, so it cannot gate on the session's close; the pre-open side
    stays gated because nothing collects before 09:15 on purpose and a row that did
    would be a defect to keep out, not a snapshot to archive.
    """
    return f"{sql_minute_of_day(ts_col)} >= {SESSION_OPEN_MINUTE}"
