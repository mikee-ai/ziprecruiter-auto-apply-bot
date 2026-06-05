#!/bin/bash
# Hourly health check for zr-bot. Logs to /home/mikeeshattuk/zr-bot/health.log.
# Auto-restarts service if dead or stalled.
set -u

LOG=/home/mikeeshattuk/zr-bot/health.log
DB=/home/mikeeshattuk/zr-bot/applications.db
RUN_LOG=/home/mikeeshattuk/zr-bot/run.log
TS=$(date -Is)

log() { echo "[$TS] $*" >> "$LOG"; }

# 1) Service alive?
STATE=$(systemctl is-active zr-bot.service 2>/dev/null || echo "unknown")
if [ "$STATE" != "active" ]; then
  log "service state=$STATE — attempting restart"
  sudo systemctl restart zr-bot.service
  sleep 10
  NEW=$(systemctl is-active zr-bot.service 2>/dev/null || echo "unknown")
  log "after restart: $NEW"
  exit 0
fi

# 2) Check progress: did the bot do anything in the last 90 minutes?
# Count rows applied in last 90 min via SQLite.
ACTIVITY=$(/home/mikeeshattuk/zr-bot/venv/bin/python - <<'PYEOF'
import sqlite3
from datetime import datetime, timedelta, timezone
c = sqlite3.connect("/home/mikeeshattuk/zr-bot/applications.db")
since = (datetime.now(timezone.utc) - timedelta(minutes=90)).isoformat()
n = c.execute("SELECT COUNT(*) FROM applications WHERE applied_at > ?", (since,)).fetchone()[0]
print(n)
PYEOF
)

# 3) If bot has been idle in active hours (not the daily-cap sleep window), restart it
HOUR=$(date +%H)
# Active hours: 6am-11pm local (skip 11pm-6am because cap may be reached + bot may be sleeping)
if [ "$HOUR" -ge 6 ] && [ "$HOUR" -le 23 ]; then
  if [ "$ACTIVITY" -eq 0 ]; then
    # Check log for "daily cap reached" — if so, bot is intentionally sleeping
    if tail -50 "$RUN_LOG" 2>/dev/null | grep -q "daily cap reached"; then
      log "service active, 0 activity in 90m, but log shows daily cap reached — OK"
    else
      log "service active but 0 activity in last 90m and no cap-reached marker — restarting"
      sudo systemctl restart zr-bot.service
    fi
  else
    log "OK (active, $ACTIVITY apps in last 90m)"
  fi
else
  log "OK (off-hours, hour=$HOUR)"
fi

# 4) Trim run.log if it's bigger than 50 MB
if [ -f "$RUN_LOG" ]; then
  SIZE=$(stat -c%s "$RUN_LOG" 2>/dev/null || echo 0)
  if [ "$SIZE" -gt 52428800 ]; then
    tail -c 10485760 "$RUN_LOG" > "$RUN_LOG.tmp" && mv "$RUN_LOG.tmp" "$RUN_LOG"
    log "trimmed run.log (was ${SIZE} bytes)"
  fi
fi
