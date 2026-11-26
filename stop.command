#!/bin/bash

# OI System - Stop Script for macOS
# Double-click this file to stop the OI System

# Get the directory where this script is located
cd "$(dirname "$0")"

if command -v docker-compose >/dev/null 2>&1; then
    DC="docker-compose"
else
    DC="docker compose"
fi

echo "============================================================"
echo "OI SYSTEM - STOPPING"
echo "============================================================"
echo ""

# Check if Docker is running
if ! docker info > /dev/null 2>&1; then
    echo "ERROR: Docker is not running!"
    echo "Cannot stop containers."
    echo ""
    read -p "Press Enter to exit..."
    exit 1
fi

echo "Stopping Docker containers..."
echo ""

# Stop containers
$DC down

if [ $? -eq 0 ]; then
    echo ""
    echo "============================================================"
    echo "OI SYSTEM STOPPED SUCCESSFULLY"
    echo "============================================================"
    echo ""
    echo "All containers have been stopped."
    echo "Data is preserved in the data/ folder."
    echo ""
    echo "To start again, run: ./start.command"
    echo ""
else
    echo ""
    echo "ERROR: Failed to stop OI System"
    echo "Check the error messages above."
    echo ""
fi

read -p "Press Enter to close this window..."
