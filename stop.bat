@echo off
REM OI System - Stop Script for Windows
REM Double-click this file to stop the OI System

cd /d "%~dp0"

where docker-compose >nul 2>&1
if errorlevel 1 (
    set DC=docker compose
) else (
    set DC=docker-compose
)

echo ============================================================
echo OI SYSTEM - STOPPING
echo ============================================================
echo.

REM Check if Docker is running
docker info >nul 2>&1
if errorlevel 1 (
    echo ERROR: Docker is not running!
    echo Cannot stop containers.
    echo.
    pause
    exit /b 1
)

echo Stopping Docker containers...
echo.

REM Stop containers
%DC% down

if %errorlevel% equ 0 (
    echo.
    echo ============================================================
    echo OI SYSTEM STOPPED SUCCESSFULLY
    echo ============================================================
    echo.
    echo All containers have been stopped.
    echo Data is preserved in the data\ folder.
    echo.
    echo To start again, run: start.bat
    echo.
) else (
    echo.
    echo ERROR: Failed to stop OI System
    echo Check the error messages above.
    echo.
)

pause
