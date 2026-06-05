#!/usr/bin/env bash
# Multi-worker zr-bot watchdog: restart any worker whose log has no recent 'applying:' or 'logged in OK'.
set -euo pipefail
THRESHOLD_MIN=12
WATCH_LOG=/home/mikeeshattuk/zr-bot/watchdog.log
now_epoch=$(date +%s)

check_worker() {
    local n="$1"
    local log="/home/mikeeshattuk/zr-bot/worker-${n}.log"
    if [ ! -f "$log" ]; then
        echo "[$(date -Iseconds)] w${n}: log missing — skip" >> "$WATCH_LOG"
        return
    fi
    local last_line
    last_line=$(grep -E 'applying:|logged in OK' "$log" 2>/dev/null | tail -1 || true)
    if [ -z "$last_line" ]; then
        echo "[$(date -Iseconds)] w${n}: no activity yet — skip" >> "$WATCH_LOG"
        return
    fi
    local ts_str=$(echo "$last_line" | awk '{print $1" "$2}' | sed 's/,.*//')
    local last_epoch=$(date -d "$ts_str" +%s 2>/dev/null || echo 0)
    local age=$(( now_epoch - last_epoch ))
    if [ "$age" -gt $(( THRESHOLD_MIN * 60 )) ]; then
        echo "[$(date -Iseconds)] w${n}: STALE (${age}s) — restarting" >> "$WATCH_LOG"
        sudo systemctl restart "zr-worker@${n}.service"
    else
        echo "[$(date -Iseconds)] w${n}: OK (${age}s)" >> "$WATCH_LOG"
    fi
}

for n in 1 2; do check_worker "$n"; done
