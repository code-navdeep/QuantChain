#!/bin/bash

# OI System - Expiry Cache for macOS
# Double-click to see what option-expiry lists the engine has cached, and
# whether any asset can no longer fill its collection cycle. Then, optionally,
# force a refresh behind a type-YES confirmation.
#
# The report is READ-ONLY. The refresh EXPIRES the cached rows so the engine
# refetches them lazily on its next collection pass - it deletes nothing and
# makes no API call itself. Safe to run during a live session: it is one short
# transaction, and SQLite is in WAL mode.
#
# Why it matters: the IV reading is computed once a day, from the full
# collection after the close, and needs two expiries - one at or under 25
# trading days away and one beyond. An asset whose cached list holds fewer live
# expiries than it is configured for collects fewer, and may get no IV reading
# that day - while its Scores row, walls, conviction, gamma and alerts all keep
# updating normally. Nothing on screen says so. This is the screen that
# shows it.
#
# Runs in a throwaway container built from the engine image; it shares the same
# ./data bind mount, and the five service containers are untouched.

cd "$(dirname "$0")"

if command -v docker-compose >/dev/null 2>&1; then
    DC="docker-compose"
else
    DC="docker compose"
fi

clear
echo "================================================"
echo "  QuantChain - Expiry Cache"
echo "================================================"
echo ""

if ! docker info >/dev/null 2>&1; then
    echo "FAILED: Docker is not running."
    echo "Please open Docker Desktop and try again."
    echo ""
    read -n 1 -s -r -p "Press any key to close..."
    echo ""
    exit 1
fi

if [ -z "$($DC images -q engine 2>/dev/null)" ]; then
    echo "First-time setup: building image (takes ~1 minute)..."
    echo ""
    if ! $DC build engine; then
        echo ""
        echo "FAILED: Image build failed."
        echo ""
        read -n 1 -s -r -p "Press any key to close..."
        echo ""
        exit 1
    fi
    echo ""
fi

$DC run --rm engine python -m tools.refresh_expiry_cache --status "$@"
EXIT_CODE=$?

echo "================================================"
echo "  Optional: force a refresh"
echo "================================================"
echo ""
echo "  Expires the cached lists so the engine refetches them"
echo "  on its next collection pass. Nothing is deleted, and"
echo "  no API call is made by this script."
echo ""
echo "  Only worth doing if an asset above is marked <<, or if"
echo "  you know the exchange has listed a new expiry."
echo ""

# The prompt lives here rather than inside the container so it does not depend
# on docker-compose run passing a TTY through for input(); the script is then
# invoked with --yes so it does not ask a second time.
read -p "  Type YES (uppercase) to refresh, anything else to skip: " confirm
if [ "$confirm" = "YES" ]; then
    echo ""
    $DC run --rm engine python -m tools.refresh_expiry_cache --clear --yes
    EXIT_CODE=$?
else
    echo ""
    echo "  Skipped. Nothing was changed."
fi

echo ""
read -n 1 -s -r -p "Press any key to close..."
echo ""
exit $EXIT_CODE
