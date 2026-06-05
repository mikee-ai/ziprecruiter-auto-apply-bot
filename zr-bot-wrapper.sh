#!/bin/bash
# Wrapper: start Xvfb on :99 then exec the bot. Used by zr-bot.service.
set -u
cd /home/mikeeshattuk/zr-bot

# Kill any stale Xvfb on :99 and stale bot processes
pkill -f 'Xvfb :99' 2>/dev/null || true
sleep 1

# Start Xvfb in background
/usr/bin/Xvfb :99 -screen 0 1366x900x24 -nolisten tcp -ac >/tmp/xvfb-zr.log 2>&1 &
XVFB_PID=$!
sleep 3

# Verify Xvfb is up
if ! kill -0 "$XVFB_PID" 2>/dev/null; then
  echo "Xvfb failed to start" >&2
  exit 1
fi

export DISPLAY=:99
export HOME=/home/mikee

# Trap so Xvfb dies with us
trap 'kill $XVFB_PID 2>/dev/null' EXIT

# Exec the bot in foreground (becomes the systemd main PID)
exec /home/mikeeshattuk/zr-bot/venv/bin/python /home/mikeeshattuk/zr-bot/bot.py
