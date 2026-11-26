@echo off
REM OI System - Expiry Cache for Windows
REM Double-click to see what option-expiry lists the engine has cached, and
REM whether any asset can no longer fill its collection cycle. Then, optionally,
REM force a refresh behind a type-YES confirmation.
REM
REM The report is READ-ONLY. The refresh EXPIRES the cached rows so the engine
REM refetches them lazily on its next collection pass - it deletes nothing and
REM makes no API call itself. Safe to run during a live session: it is one short
REM transaction, and SQLite is in WAL mode.
REM
REM Why it matters: the IV reading is computed once a day, from the full
REM collection after the close, and needs two expiries - one at or under 25
REM trading days away and one beyond. An asset whose cached list holds fewer live
REM expiries than it is configured for collects fewer, and may get no IV reading
REM that day - while its Scores row, walls, conviction, gamma and alerts all keep
REM updating normally. Nothing on screen says so. This is the screen
REM that shows it.
REM
REM Runs in a throwaway container built from the engine image; it shares the
REM same .\data bind mount, and the five service containers are untouched.

cd /d "%~dp0"

where docker-compose >nul 2>&1
if %errorlevel%==0 (
    set "DC=docker-compose"
) else (
    set "DC=docker compose"
)

cls
echo ================================================
echo   QuantChain - Expiry Cache
echo ================================================
echo.

docker info >nul 2>&1
if not %errorlevel%==0 (
    echo FAILED: Docker is not running.
    echo Please open Docker Desktop and try again.
    echo.
    pause
    exit /b 1
)

for /f %%i in ('%DC% images -q engine 2^>nul') do set "HAVE_IMAGE=%%i"
if not defined HAVE_IMAGE (
    echo First-time setup: building image ^(takes ~1 minute^)...
    echo.
    %DC% build engine
    REM "if errorlevel 1" is read when this line runs. A %%errorlevel%% inside
    REM this bracketed block would be filled in before the build had run.
    if errorlevel 1 (
        echo.
        echo FAILED: Image build failed.
        echo.
        pause
        exit /b 1
    )
    echo.
)

%DC% run --rm engine python -m tools.refresh_expiry_cache --status %*
set EXIT_CODE=%errorlevel%

echo ================================================
echo   Optional: force a refresh
echo ================================================
echo.
echo   Expires the cached lists so the engine refetches them
echo   on its next collection pass. Nothing is deleted, and
echo   no API call is made by this script.
echo.
echo   Only worth doing if an asset above is marked ^<^<, or if
echo   you know the exchange has listed a new expiry.
echo.

REM The prompt lives here rather than inside the container so it does not depend
REM on docker-compose run passing a TTY through for input(); the script is then
REM invoked with --yes so it does not ask a second time.
set /p confirm="  Type YES (uppercase) to refresh, anything else to skip: "
if "%confirm%"=="YES" (
    echo.
    %DC% run --rm engine python -m tools.refresh_expiry_cache --clear --yes
    REM "call" reads the result when this line runs, not when the block was read.
    call set "EXIT_CODE=%%errorlevel%%"
) else (
    echo.
    echo   Skipped. Nothing was changed.
)

echo.
pause
exit /b %EXIT_CODE%
