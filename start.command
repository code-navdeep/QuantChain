#!/bin/bash

# OI System - Start Script for macOS
# Double-click this file to start the OI System

# Get the directory where this script is located
cd "$(dirname "$0")"

if command -v docker-compose >/dev/null 2>&1; then
    DC="docker-compose"
else
    DC="docker compose"
fi

echo "============================================================"
echo "OI SYSTEM - STARTING"
echo "============================================================"
echo ""

# Check if Docker is running
if ! docker info > /dev/null 2>&1; then
    echo "ERROR: Docker is not running!"
    echo "Please start Docker Desktop and try again."
    echo ""
    read -p "Press Enter to exit..."
    exit 1
fi

# The settings file. The engine needs the Dhan login to collect data, and the
# dashboard refuses to start without a username and password.
missing=""
if [ ! -f .env ]; then
    missing="DHAN_CLIENT_ID DHAN_ACCESS_TOKEN DASHBOARD_USER DASHBOARD_PASSWORD"
else
    for key in DHAN_CLIENT_ID DHAN_ACCESS_TOKEN DASHBOARD_USER DASHBOARD_PASSWORD; do
        if ! grep -Eq "^[[:space:]]*${key}[[:space:]]*=[[:space:]]*[^[:space:]#]" .env; then
            missing="$missing $key"
        fi
    done
fi
if [ -n "$missing" ]; then
    echo "ERROR: the settings file .env is missing or incomplete."
    echo ""
    echo "Copy .env.example to a file named .env in this folder and fill in:"
    for key in $missing; do
        echo "  $key"
    done
    echo ""
    echo "See README.md, 'Setup'."
    read -p "Press Enter to exit..."
    exit 1
fi

# Check if schedule configs exist
if [ ! -f schedule_config.json ]; then
    echo "ERROR: schedule_config.json not found!"
    echo ""
    read -p "Press Enter to exit..."
    exit 1
fi

# The asset registry. config/asset_config.py reads and VALIDATES this at import,
# and raises if it is missing or malformed — so every one of the five services
# dies on startup and `restart: unless-stopped` retries for ever. Checking it
# here turns a five-container crash loop into one line of text.
if [ ! -f assets/assets_select.csv ]; then
    echo "ERROR: assets/assets_select.csv not found!"
    echo "Every service validates it at import; without it none will start."
    echo ""
    read -p "Press Enter to exit..."
    exit 1
fi

echo "Starting Docker containers..."
echo ""

# Build and start containers
$DC up -d --build

if [ $? -eq 0 ]; then
    echo ""
    echo "============================================================"
    echo "OI SYSTEM STARTED SUCCESSFULLY"
    echo "============================================================"
    echo ""
    echo "Services running:"
    echo "  - OI Engine (data collector)"
    echo "  - OHLC Engine (price collector)"
    echo "  - OI Daemon (component calculator)"
    echo "  - Hit Trigger Daemon (alert system)"
    echo "  - Dashboard (http://localhost:8055)"
    echo ""
    echo "View logs with: $DC logs -f"
    echo "Stop system with: ./stop.command"
    echo ""
    # WAIT FOR IT TO ANSWER, don't guess. The dashboard declares start_period:60s
    # and depends_on oi-daemon + hit-daemon, so a fixed 5-second sleep opened the
    # browser on a connection-refused page and made a healthy start look broken.
    # Any HTTP code means it is serving — 401 is expected, BasicAuth is on.
    printf "Waiting for the dashboard to come up"
    for _ in $(seq 1 45); do
        code=$(curl -s -o /dev/null -w '%{http_code}' http://localhost:8055 2>/dev/null)
        if [ -n "$code" ] && [ "$code" != "000" ]; then
            echo " ready."
            open http://localhost:8055
            break
        fi
        printf "."
        sleep 2
    done
    if [ -z "$code" ] || [ "$code" = "000" ]; then
        echo ""
        echo "Dashboard did not answer within 90s. It may still be starting."
        echo "Check with: $DC logs -f dashboard"
    fi
else
    echo ""
    echo "ERROR: Failed to start OI System"
    echo "Check the error messages above."
    echo ""
fi

read -p "Press Enter to close this window..."
