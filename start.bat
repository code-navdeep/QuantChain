@echo off
REM OI System - Start Script for Windows
REM Double-click this file to start the OI System

cd /d "%~dp0"

where docker-compose >nul 2>&1
if errorlevel 1 (
    set DC=docker compose
) else (
    set DC=docker-compose
)

echo ============================================================
echo OI SYSTEM - STARTING
echo ============================================================
echo.

REM Check if Docker is running
docker info >nul 2>&1
if errorlevel 1 (
    echo ERROR: Docker is not running!
    echo Please start Docker Desktop and try again.
    echo.
    pause
    exit /b 1
)

REM The settings file. The engine needs the Dhan login to collect data, and the
REM dashboard refuses to start without a username and password.
set ENV_OK=1
if not exist .env set ENV_OK=0
if "%ENV_OK%"=="1" (
    for %%K in (DHAN_CLIENT_ID DHAN_ACCESS_TOKEN DASHBOARD_USER DASHBOARD_PASSWORD) do (
        findstr /r /c:"^ *%%K *= *[^ #]" .env >nul 2>&1 || set ENV_OK=0
    )
)
if "%ENV_OK%"=="0" (
    echo ERROR: the settings file .env is missing or incomplete.
    echo.
    echo Copy .env.example to a file named .env in this folder and fill in
    echo DHAN_CLIENT_ID, DHAN_ACCESS_TOKEN, DASHBOARD_USER and DASHBOARD_PASSWORD.
    echo See README.md, "Setup".
    echo.
    pause
    exit /b 1
)

REM Check if schedule configs exist
if not exist schedule_config.json (
    echo ERROR: schedule_config.json not found!
    echo.
    pause
    exit /b 1
)

REM The asset registry. config\asset_config.py reads and VALIDATES this at
REM import, and raises if it is missing or malformed — so every one of the five
REM services dies on startup and restart: unless-stopped retries for ever.
REM Checking it here turns a five-container crash loop into one line of text.
if not exist assets\assets_select.csv (
    echo ERROR: assets\assets_select.csv not found!
    echo Every service validates it at import; without it none will start.
    echo.
    pause
    exit /b 1
)

echo Starting Docker containers...
echo.

REM Build and start containers
%DC% up -d --build

if %errorlevel% equ 0 (
    echo.
    echo ============================================================
    echo OI SYSTEM STARTED SUCCESSFULLY
    echo ============================================================
    echo.
    echo Services running:
    echo   - OI Engine ^(data collector^)
    echo   - OHLC Engine ^(price collector^)
    echo   - OI Daemon ^(component calculator^)
    echo   - Hit Trigger Daemon ^(alert system^)
    echo   - Dashboard ^(http://localhost:8055^)
    echo.
    echo View logs with: %DC% logs -f
    echo Stop system with: stop.bat
    echo.
    REM WAIT FOR IT TO ANSWER, don't guess. The dashboard declares
    REM start_period:60s and depends_on oi-daemon + hit-daemon, so a fixed
    REM 5-second sleep opened the browser on a connection-refused page and made
    REM a healthy start look broken. curl exits 7 when it cannot connect; any
    REM other exit means it is serving — 401 is expected, BasicAuth is on.
    call :wait_for_dashboard
) else (
    echo.
    echo ERROR: Failed to start OI System
    echo Check the error messages above.
    echo.
)

pause
REM exit /b before the label, or batch falls straight through into the
REM subroutine and runs it a second time.
exit /b


:wait_for_dashboard
<nul set /p "=Waiting for the dashboard to come up"
for /l %%i in (1,1,45) do (
    curl -s -o nul http://localhost:8055 >nul 2>&1
    if not errorlevel 7 (
        echo  ready.
        start http://localhost:8055
        exit /b
    )
    <nul set /p "=."
    timeout /t 2 /nobreak >nul
)
echo.
echo Dashboard did not answer within 90s. It may still be starting.
echo Check with: %DC% logs -f dashboard
exit /b
