#!/usr/bin/env bash
set -euo pipefail
cd /home/mikeeshattuk/zr-bot
export DISPLAY=:99
# Start a per-worker Xvfb to keep Chromium happy
DISP_NUM=$((98 + ZR_WORKER_ID))
export DISPLAY=":${DISP_NUM}"
if ! pgrep -f "Xvfb :${DISP_NUM} " >/dev/null; then
  Xvfb ":${DISP_NUM}" -screen 0 1366x900x24 -nolisten tcp -ac &
  sleep 1
fi
exec /home/mikeeshattuk/zr-bot/venv/bin/python /home/mikeeshattuk/zr-bot/bot.py
