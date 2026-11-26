#!/bin/bash

# OI System - Nuke Script for macOS
# Double-click at the monthly expiry roll to wipe the CYCLE-SCOPED data and
# start the new contract cycle clean.
#
# DELETES (cycle-scoped - about the cycle just ended):
#   options_database.db   raw chains; pruned to 5 days anyway
#   data/logs             per-service log files
#
# PRESERVES (long-term history - these span cycles by design):
#   component_scores.db   OI scores - 90 trading-day retention, pruned at EOD
#                         (2026-11-14; wiped here until then)
#   theses.db             theses + the shift log - closed theses older than 90
#                         trading days are pruned at EOD, open ones never;
#                         theses on expired contracts are closed at EOD
#   alerts_oi.db          alerts - 90 trading-day retention, pruned at EOD
#   historical.db         daily closes - the sole source for every RV window
#   gex_signals.db        90 trading-day retention
#   iv_signals.db         253 trading-day retention
#   holidays.txt          NSE holiday calendar
#
# Why the three moved to PRESERVES: the dashboard's History drawer and the
# 30-day sentiment chart read them, and a 22-day wipe left neither with what it
# claimed. A dated prune in eod/cleanup_signal_history.py bounds them instead.
#
# data/eod_last_run.txt is NOT a database and is kept on purpose: it holds the
# date of the last close-of-day run, and a reset in the evening of a trading day
# followed by a restart must not run that day's close-of-day again.
#
# There are no JSON state files to clear. The scorer keeps no state between
# snapshots and reads nothing it wrote.
#
# Make sure the app is not running before executing.

cd "$(dirname "$0")"

echo "============================================================"
echo "OI SYSTEM - NUKE (monthly reset)"
echo "============================================================"
echo ""
echo "WARNING: Make sure the app is not running before proceeding."
echo ""
echo "This will PERMANENTLY DELETE:"
echo "  - options_database.db   (raw chains - this cycle)"
echo "  - all logs               (data/logs)"
echo ""
echo "This will PRESERVE (long-term history, spans cycles):"
echo "  - component_scores.db   (OI scores - 90 trading-day retention at EOD)"
echo "  - theses.db             (theses + shift history - 90 trading-day retention at EOD)"
echo "  - alerts_oi.db          (alerts - 90 trading-day retention at EOD)"
echo "  - historical.db         (daily closes - every RV window)"
echo "  - gex_signals.db"
echo "  - iv_signals.db"
echo "  - holidays.txt"
echo ""

# Type-to-confirm guard
read -p 'Type YES (uppercase) to confirm the wipe: ' confirm
if [ "$confirm" != "YES" ]; then
    echo ""
    echo "Aborted. Nothing was deleted."
    echo ""
    read -p "Press Enter to close this window..."
    exit 0
fi

echo ""
echo "Deleting the raw chains and logs..."
rm -f data/options_database.db*
rm -rf data/logs
mkdir -p data/logs

echo ""
echo "============================================================"
echo "NUKE COMPLETE"
echo "============================================================"
echo ""
echo "Raw chains and logs wiped. Everything else preserved."
echo "Databases will rebuild cleanly on next run."
echo ""
read -p "Press Enter to close this window..."
