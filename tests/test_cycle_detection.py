#!/usr/bin/env python3
"""
Cadence-aware expiry cycle detection (oi.py).

Validates:
  - analytics.temporal.expiry_cadence_weekday  (BSE/Sensex = Thursday, NSE = Tuesday)
  - analytics.temporal.total_cycle_days        (monthly = 22, weekly = 5),
    including the holiday-shifted monthly case that the old last-Thursday code
    and a naive weekday-off-the-date approach both mis-classified.

Both were ComponentCalculator methods until 2026-08-05. The maths is unchanged —
only the arguments moved: the exchange is looked up by the caller, and holidays
are passed in, because analytics/ does no I/O. ComponentCalculator is still used
here purely to load real CSV metadata; __init__ never runs, so no database is
touched.

The market facts behind it: NSE expiries fall on Tuesday and BSE's (Sensex) on
Thursday; the monthly expiry is the last such weekday of the month; a holiday
rolls an expiry back to the previous trading day.

Run:  venv/bin/python tests/test_cycle_detection.py
"""
import os
import sys
import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from calc.oi import ComponentCalculator, _HOLIDAYS
from analytics import temporal


def _wd(s):
    return datetime.datetime.strptime(s, "%Y-%m-%d").strftime("%a")


def main():
    c = ComponentCalculator.__new__(ComponentCalculator)   # skip heavy __init__
    c.asset_metadata = c._load_asset_metadata()

    ok = True
    assert datetime.date(2026, 5, 28) in _HOLIDAYS, "expected 28/05/2026 in holidays.txt"

    print("[cadence] BSE=Thu(3), NSE=Tue(1)")

    # CSV-DRIVEN. The lookup reproduces the removed method's body exactly. The
    # second case is why cadence is read off the asset's exchange and never off
    # its name.
    for sym, exp, note in [
        ("asset_2885_NSE_EQ",  1, "RELIANCE (NSE)"),
        ("asset_19585_NSE_EQ", 1, "stock literally named 'BSE' but exchange=NSE"),
    ]:
        exchange = c.asset_metadata.get(sym, {}).get('exchange', 'NSE')
        got = temporal.expiry_cadence_weekday(exchange)
        ok &= got == exp
        print(f"  {'PASS' if got == exp else 'FAIL'} {sym:20} -> {got} (exp {exp})  {note}")

    # LITERAL, not a CSV lookup. Sensex was the only BSE asset and was removed on
    # 2026-08-10, with Nifty, as the two weekly-expiry instruments. A CSV lookup
    # would now fall back to 'NSE' and this
    # case would claim to test the BSE branch while actually exercising the
    # default. The branch itself stays in temporal.expiry_cadence_weekday for
    # when the asset returns, so it stays covered — from the literal.
    bse_assets = [s for s, m in c.asset_metadata.items() if m.get('exchange') == 'BSE']
    if bse_assets:
        print(f"  NOTE {len(bse_assets)} BSE asset(s) are back ({bse_assets[0]} …) — "
              f"restore the CSV-driven case above")
    for exchange, exp, note in [
        ("BSE", 3, "BSE -> Thursday (Sensex, when tracked)"),
        ("NSE", 1, "NSE -> Tuesday"),
    ]:
        got = temporal.expiry_cadence_weekday(exchange)
        ok &= got == exp
        print(f"  {'PASS' if got == exp else 'FAIL'} exchange={exchange:<12} -> {got} (exp {exp})  {note}")

    print("\n[cycle] 22=monthly, 5=weekly")
    for expiry, cad, exp, note in [
        ("2026-07-28", 1, 22, "last Tue Jul -> monthly"),
        ("2026-08-25", 1, 22, "last Tue Aug -> monthly"),
        ("2026-09-29", 1, 22, "last Tue Sep -> monthly"),
        ("2026-07-21", 1,  5, "2nd-last Tue Jul -> weekly"),
        ("2026-05-27", 3, 22, "Sensex monthly: nominal Thu 28 (Bakr-Eid) rolled back to Wed 27"),
        ("2026-05-21", 3,  5, "earlier Thu May -> weekly"),
    ]:
        got = temporal.total_cycle_days(expiry, cad, _HOLIDAYS)
        ok &= got == exp
        print(f"  {'PASS' if got == exp else 'FAIL'} {expiry} ({_wd(expiry)}) cad={cad} "
              f"-> {got:2} (exp {exp:2})  {note}")

    print("\nALL PASS" if ok else "\nSOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
