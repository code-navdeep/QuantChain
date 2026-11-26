@echo off
REM OI System - Nuke Script for Windows
REM Double-click at the monthly expiry roll to wipe the CYCLE-SCOPED data and
REM start the new contract cycle clean.
REM
REM DELETES (cycle-scoped - about the cycle just ended):
REM   options_database.db   raw chains; pruned to 5 days anyway
REM   data\logs             per-service log files
REM
REM PRESERVES (long-term history - these span cycles by design):
REM   component_scores.db   OI scores - 90 trading-day retention, pruned at EOD
REM                         (2026-11-14; wiped here until then)
REM   theses.db             theses + the shift log - closed theses older than 90
REM                         trading days are pruned at EOD, open ones never;
REM                         theses on expired contracts are closed at EOD
REM   alerts_oi.db          alerts - 90 trading-day retention, pruned at EOD
REM   historical.db         daily closes - the sole source for every RV window
REM   gex_signals.db        90 trading-day retention
REM   iv_signals.db         253 trading-day retention
REM   holidays.txt          NSE holiday calendar
REM
REM Why the three moved to PRESERVES: the dashboard's History drawer and the
REM 30-day sentiment chart read them, and a 22-day wipe left neither with what it
REM claimed. A dated prune in eod\cleanup_signal_history.py bounds them instead.
REM
REM data\eod_last_run.txt is NOT a database and is kept on purpose: it holds the
REM date of the last close-of-day run, and a reset in the evening of a trading day
REM followed by a restart must not run that day's close-of-day again.
REM
REM There are no JSON state files to clear. The scorer keeps no state between
REM snapshots and reads nothing it wrote.
REM
REM Make sure the app is not running before executing.

cd /d "%~dp0"

echo ============================================================
echo OI SYSTEM - NUKE (monthly reset)
echo ============================================================
echo.
echo WARNING: Make sure the app is not running before proceeding.
echo.
echo This will PERMANENTLY DELETE:
echo   - options_database.db   (raw chains - this cycle)
echo   - all logs               (data\logs)
echo.
echo This will PRESERVE (long-term history, spans cycles):
echo   - component_scores.db   (OI scores - 90 trading-day retention at EOD)
echo   - theses.db             (theses + shift history - 90 trading-day retention at EOD)
echo   - alerts_oi.db          (alerts - 90 trading-day retention at EOD)
echo   - historical.db         (daily closes - every RV window)
echo   - gex_signals.db
echo   - iv_signals.db
echo   - holidays.txt
echo.

REM Type-to-confirm guard
set /p confirm="Type YES (uppercase) to confirm the wipe: "
if not "%confirm%"=="YES" (
    echo.
    echo Aborted. Nothing was deleted.
    echo.
    pause
    exit /b 0
)

echo.
echo Deleting the raw chains and logs...
del /f /q data\options_database.db* 2>nul
if exist data\logs rmdir /s /q data\logs
mkdir data\logs

echo.
echo ============================================================
echo NUKE COMPLETE
echo ============================================================
echo.
echo Raw chains and logs wiped. Everything else preserved.
echo Databases will rebuild cleanly on next run.
echo.
pause
