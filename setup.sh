#!/bin/bash
# One-time setup for the ZipRecruiter bot.
set -e
cd "$(dirname "$0")"

echo "[1/3] Creating venv..."
python3 -m venv venv
source venv/bin/activate

echo "[2/3] Installing Python deps..."
pip install --upgrade pip > /dev/null
pip install -r requirements.txt

echo "[3/3] Installing Playwright Chromium browser..."
python -m playwright install chromium
python -m playwright install-deps chromium 2>&1 | tail -5 || true

echo
echo "Setup done. To run:"
echo "  cd /home/mikee/zr-bot && source venv/bin/activate && DISPLAY=:0 python bot.py"
echo
echo "First run, you'll need to log into ZipRecruiter manually in the browser window."
echo "If you don't have a display, set DISPLAY to one accessible via VNC/CRD."
