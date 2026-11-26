"""
Display formatting for the dashboard.

Split out of `utils.py` on 2026-08-28, which held this alongside the
strike-position convention and the time-block convention under one name meaning
"list". Nothing here changed.

It landed in `dashboard/` rather than `market/` deliberately: lakh-and-crore
notation is a RENDERING decision, not a market fact, and the only consumer is the
detail panel — the Total OI card's two OI figures and the gamma card's metric
values. Nothing in the scoring or alerting path formats a number for a human.

`_badge_expiry` and `_format_age` joined it at the dashboard split on 2026-08-28.
Every function here is a pure value-to-string rendering with no project imports
and no I/O — `datetime` is the only dependency in the file, and only
`_badge_expiry` needs it.
"""

from datetime import datetime


def format_indian_number(value: float) -> str:
    """Format a number in Indian style with K, L, Cr descriptors.

    Examples:
        1,23,45,678  →  '1.23 Cr'
        5,67,890     →  '5.68 L'
        12,345       →  '12.35 K'
        800          →  '800'
    """
    if value >= 10_000_000:   # 1 Crore
        return f"{value / 10_000_000:.2f} Cr"
    elif value >= 100_000:    # 1 Lakh
        return f"{value / 100_000:.2f} L"
    elif value >= 1_000:      # 1 Thousand
        return f"{value / 1_000:.2f} K"
    else:
        return f"{value:.0f}"


def _badge_expiry(expiry):
    """
    `'2026-08-28'` -> `'28Aug'` — the compact form the marquee badge carries.

    Deliberately tighter than the tooltip's `28 Aug`: since the marquee now shows
    one badge per (asset, EXPIRY), a multi-expiry asset produces several badges
    that would otherwise differ only by strike, and the expiry has to fit inline
    without crowding the name.

    No `lstrip('0')` is needed. Expiries are the last cadence-weekday of a month
    — the monthly expiry is that month's last Tuesday on NSE — so the day is
    always late in the month (the 22nd to the 31st, or a day or two earlier when
    a holiday moves the expiry back) and never carries a leading zero — unlike
    the tooltip, which strips one
    because it was written against a general date.

    Guarded like every other field here: a malformed or missing expiry degrades
    to a marker rather than raising, because one bad row must not take down the
    whole ticker.
    """
    try:
        return datetime.strptime(expiry, "%Y-%m-%d").strftime("%d%b")
    except (ValueError, TypeError):
        return expiry or '—'


def _format_age(seconds: float) -> str:
    """Seconds since a heartbeat was written, as `45s` / `3m 12s` / `2h 05m`."""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"
