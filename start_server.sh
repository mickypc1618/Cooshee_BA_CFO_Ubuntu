#!/usr/bin/env bash
# ============================================================
# Cooshee BA CFO - Server Launcher (Linux)
# Run this file in your terminal to start the dashboard.
# ============================================================

# Get the directory where this script is located
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"
cd "$SCRIPT_DIR"

# Title of terminal (if supported by terminal emulator)
echo -ne "\033]0;Cooshee BA CFO Server\007"

# Check for Python 3
if command -v python3 >/dev/null 2>&1; then
    PY_CMD="python3"
elif command -v python >/dev/null 2>&1; then
    PY_CMD="python"
else
    echo ""
    echo "=================================================================="
    echo " [ERROR] Python was not found on this PC."
    echo ""
    echo " Install Python 3.10 or newer using your package manager."
    echo " (e.g., sudo apt install python3)"
    echo "=================================================================="
    echo ""
    read -p "Press [Enter] to exit..."
    exit 1
fi

echo ""
echo "=================================================================="
echo " Starting Cooshee BA CFO ..."
echo " Folder: $SCRIPT_DIR"
echo ""
echo " Your browser will open automatically when the server is ready."
echo " KEEP THIS TERMINAL OPEN TO BE ABLE TO USE THE DASHBOARD"
echo ""
echo " TO STOP THE SERVER"
echo " Press Ctrl+C in this terminal window."
echo "=================================================================="
echo ""

# Run python server script
$PY_CMD BA_server.py
EXITCODE=$?

echo ""
echo "=================================================================="
if [ $EXITCODE -eq 0 ]; then
    echo " Server stopped."
else
    echo " Server exited with code $EXITCODE."
    echo " If this was unexpected, take a screenshot of the messages"
    echo " above and send them to feedback@gamer.cooshee.com"
fi
echo "=================================================================="
echo ""
read -p "Press [Enter] to exit..."
