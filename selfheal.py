#!/home/mikeeshattuk/zr-bot/venv/bin/python3
"""zr-bot self-healing watcher with iMessage alerts.

Runs every 5 min from cron. Detects failure modes per worker + globally
and applies targeted fixes. Sends iMessage on critical events with
dedup so we don't spam.
"""

import os, re, json, time, sqlite3, subprocess, datetime as dt, urllib.request, urllib.parse, uuid
from pathlib import Path

ROOT       = Path("/home/mikeeshattuk/zr-bot")
LOG        = ROOT / "selfheal.log"
HEALTH     = ROOT / "health.json"
DB         = ROOT / "applications.db"
WORKERS    = [1, 2]
STALE_MIN  = 12
OOM_MB     = 3000
LLM_PRIMARY  = "http://127.0.0.1:4000/v1/models"
LLM_FALLBACK = "http://127.0.0.1:11434/api/tags"
LITELLM_KEY  = open("/home/mikeeshattuk/litellm-proxy/.master-key").read().strip().split("=", 1)[1]
RESTART_HISTORY = ROOT / "selfheal-restarts.json"
CRASH_LOOP_WINDOW = 30 * 60
CRASH_LOOP_MAX    = 5
ALERT_STATE = ROOT / "selfheal-alerts.json"   # dedup tracking
ALERT_DEDUP_S = 3 * 3600                       # don't repeat same alert within 3h
HOURLY_FLOOR  = 8                              # alert if <8 submitted in last hour during active hours

# --- iMessage bridge ---
BB_URL    = "http://192.168.0.103:1234"
BB_PW     = os.getenv("BB_PW", "")
BB_PHONE  = "+15037840228"
BB_METHOD = "private-api"

now      = dt.datetime.now()
now_utc  = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
state    = {"ts": now.isoformat(), "workers": {}, "global": {}, "actions": [], "alerts": []}

def log(msg):
    line = f"[{now.isoformat()}] {msg}"
    print(line)
    with open(LOG, "a") as f:
        f.write(line + "\n")

def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout.strip()

# --- Alert dedup + send ---

def _alerts_load():
    if ALERT_STATE.exists():
        try: return json.loads(ALERT_STATE.read_text())
        except Exception: return {}
    return {}

def _alerts_save(d):
    ALERT_STATE.write_text(json.dumps(d))

def alert(key, body, *, force=False):
    """Send iMessage. Dedupes on `key` for ALERT_DEDUP_S seconds unless force=True."""
    d = _alerts_load()
    last = d.get(key, 0)
    if not force and (time.time() - last) < ALERT_DEDUP_S:
        log(f"  ALERT-SKIP ({key}): within dedup window")
        return False
    payload = {
        "chatGuid": f"iMessage;-;{BB_PHONE}",
        "tempGuid": uuid.uuid4().hex,
        "addresses": [BB_PHONE],
        "message": body,
        "method": BB_METHOD,
    }
    url = f"{BB_URL}/api/v1/message/text?password={urllib.parse.quote(BB_PW)}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
        headers={"Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            resp = json.loads(r.read().decode())
            ok = resp.get("status") == 200
        if ok:
            d[key] = time.time()
            _alerts_save(d)
            log(f"  ALERT SENT: {key}")
            state["alerts"].append({"key": key, "body": body[:120]})
            return True
        log(f"  ALERT FAIL: {key} -> {resp.get('message','?')}")
    except Exception as e:
        log(f"  ALERT BRIDGE DOWN ({key}): {e}")
        # Queue to outbox so we can flush later
        ob = ROOT / "imessage-outbox"
        ob.mkdir(exist_ok=True)
        (ob / f"{int(time.time())}_{key}.txt").write_text(body)
    return False

def flush_outbox():
    ob = ROOT / "imessage-outbox"
    if not ob.exists(): return
    pending = sorted(ob.glob("*.txt"))
    if not pending: return
    for p in pending[:10]:  # cap drain rate
        body = p.read_text()
        # bypass dedup since these are already queued real events
        payload = {
            "chatGuid": f"iMessage;-;{BB_PHONE}",
            "tempGuid": uuid.uuid4().hex,
            "addresses": [BB_PHONE],
            "message": body,
            "method": BB_METHOD,
        }
        url = f"{BB_URL}/api/v1/message/text?password={urllib.parse.quote(BB_PW)}"
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
            headers={"Content-Type":"application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                if json.loads(r.read().decode()).get("status") == 200:
                    p.unlink()
                    log(f"  drained outbox: {p.name}")
        except Exception:
            break  # bridge still down

def restart_unit(unit, reason):
    history = []
    if RESTART_HISTORY.exists():
        try: history = json.loads(RESTART_HISTORY.read_text())
        except Exception: history = []
    cutoff = time.time() - CRASH_LOOP_WINDOW
    history = [h for h in history if h["ts"] > cutoff]
    same = [h for h in history if h["unit"] == unit]
    if len(same) >= CRASH_LOOP_MAX:
        log(f"  CRASH-LOOP: {unit} has been restarted {len(same)}x in 30min — escalating")
        alert(f"crashloop:{unit}",
              f"⚠️ zr-bot CRASH-LOOP\n{unit} restarted {len(same)}x in 30 min.\nReason last try: {reason}\nNot restarting again. Please check.")
        state["actions"].append({"unit": unit, "action": "suppressed", "reason": reason})
        return False
    sh(f"sudo systemctl restart {unit}")
    history.append({"ts": time.time(), "unit": unit, "reason": reason})
    RESTART_HISTORY.write_text(json.dumps(history))
    log(f"  RESTART {unit}: {reason}")
    state["actions"].append({"unit": unit, "action": "restart", "reason": reason})
    return True

# --- Global checks ---

def check_llm_primary():
    try:
        req = urllib.request.Request(LLM_PRIMARY, headers={"Authorization": f"Bearer {LITELLM_KEY}"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status == 200
    except Exception: return False

def check_llm_fallback():
    try:
        with urllib.request.urlopen(LLM_FALLBACK, timeout=5) as r:
            return r.status == 200
    except Exception: return False


# Proxy healthcheck — verifies tinyproxy on spark-llm can tunnel external HTTPS.
PROXY_URL = "http://spark-llm:8888"

def check_proxy():
    """Confirm spark-llm:8888 tunnels HTTPS to an external host."""
    try:
        req = urllib.request.Request("https://www.cloudflare.com/cdn-cgi/trace")
        ph = urllib.request.ProxyHandler({"http": PROXY_URL, "https": PROXY_URL})
        opener = urllib.request.build_opener(ph)
        with opener.open(req, timeout=8) as r:
            return r.status == 200
    except Exception:
        return False


def proxy_check_and_alert():
    ok = check_proxy()
    state["global"]["proxy_ok"] = ok
    if not ok:
        log("  PROXY: spark-llm:8888 unreachable or not tunneling")
        alert("proxy-down",
              "zr-bot PROXY: spark-llm:8888 is down or not tunneling. Bot cannot reach ZipRecruiter. "
              "Fix on Spark: sudo systemctl restart tinyproxy")


def llm_failover_if_needed():
    primary_ok = check_llm_primary()
    state["global"]["llm_primary_ok"] = primary_ok
    bot = ROOT / "bot.py"
    src = bot.read_text()
    on_fallback = 'base_url="http://127.0.0.1:11434/v1"' in src
    if primary_ok and on_fallback:
        new = src.replace('base_url="http://127.0.0.1:11434/v1"', 'base_url="http://127.0.0.1:4000"')
        new = new.replace('"llama3.2:3b"', '"qwen3.6-27b-instruct"')
        bot.write_text(new)
        log("  LLM: primary recovered, switched back to DGX")
        for w in WORKERS: restart_unit(f"zr-worker@{w}.service", "llm-primary-recovered")
        alert("llm-recovered", "✅ zr-bot LLM: DGX qwen3.6-27b is back, switched off Ollama fallback.")
        return
    if primary_ok: return
    fallback_ok = check_llm_fallback()
    state["global"]["llm_fallback_ok"] = fallback_ok
    if not fallback_ok:
        log("  LLM: BOTH endpoints down")
        alert("llm-both-down", "🚨 zr-bot LLM: DGX (LiteLLM:4000) AND local Ollama both unreachable. Bot will run blind on screening questions.")
        return
    if not on_fallback:
        new = src.replace('base_url="http://127.0.0.1:4000"', 'base_url="http://127.0.0.1:11434/v1"')
        new = new.replace('"qwen3.6-27b-instruct"', '"llama3.2:3b"')
        bot.write_text(new)
        log("  LLM: failed over to local Ollama")
        for w in WORKERS: restart_unit(f"zr-worker@{w}.service", "llm-failover")
        alert("llm-failover", "⚠️ zr-bot LLM: DGX down, failed over to local Ollama qwen3-vl:30b-a3b-instruct on mikee-EQ.")

def disk_space_check():
    out = sh("df --output=pcent / | tail -1").rstrip("%").strip()
    try: pct = int(out)
    except Exception: pct = 0
    state["global"]["disk_pct"] = pct
    if pct >= 95:
        alert("disk-95", f"🚨 zr-bot host: disk {pct}% full. Cleaning logs/screenshots automatically; investigate if it persists.")
    if pct >= 92:
        log(f"  DISK: {pct}% — vacuuming")
        sh("find /home/mikeeshattuk/zr-bot/screenshots -type f -mtime +30 -delete")
        for w in WORKERS:
            f = ROOT / f"worker-{w}.log"
            if f.exists() and f.stat().st_size > 100*1024*1024:
                sh(f"tail -c 5242880 {f} > {f}.tmp && mv {f}.tmp {f}")

def reap_orphan_chromium():
    for w in WORKERS:
        pids = sh(f"pgrep -f 'chrome-linux64/chrome.*zr-bot/profile-{w}'").split()
        if not pids: continue
        active = sh(f"systemctl is-active zr-worker@{w}.service") == "active"
        if not active:
            log(f"  ORPHAN chromium for w{w} ({len(pids)} pids) — killing")
            sh(f"pkill -9 -f 'chrome-linux64/chrome.*zr-bot/profile-{w}' || true")
            sh(f"pkill -9 -f 'Xvfb :{98+w} ' || true")
            sh(f"rm -f /home/mikeeshattuk/zr-bot/profile-{w}/Singleton* /home/mikeeshattuk/zr-bot/profile-{w}/lockfile")

# --- Per-worker checks ---

def parse_last_event(log_path, pattern):
    if not log_path.exists(): return None
    out = sh(f"tail -n 800 {log_path} | grep -E '{pattern}' | tail -1")
    if not out: return None
    m = re.match(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})', out)
    if not m: return None
    return dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")

def worker_rss_mb(w):
    out = sh(f"pgrep -f 'ZR_WORKER_ID={w}|profile-{w}'")
    if not out: return 0
    pid = out.splitlines()[0]
    rss = sh(f"awk '/VmRSS/ {{print $2}}' /proc/{pid}/status 2>/dev/null") or "0"
    try: return int(rss) // 1024
    except Exception: return 0

def check_worker(w):
    unit = f"zr-worker@{w}.service"
    log_file = ROOT / f"worker-{w}.log"
    rec = {"unit": unit}
    state["workers"][f"w{w}"] = rec

    active = sh(f"systemctl is-active {unit}") == "active"
    rec["active"] = active
    if not active:
        restart_unit(unit, "service-not-active")
        return

    last = parse_last_event(log_file, "applying:|logged in OK|advanced past|-> submitted|-> external_ats|-> apply_no_modal|-> no_apply_button|page [0-9]+ fully processed|== keyword:|goto https")
    age_s = int((now - last).total_seconds()) if last else None
    rec["last_event"] = last.isoformat() if last else None
    rec["age_s"] = age_s

    waiting_count = int(sh(f"tail -n 200 {log_file} | grep -c 'waiting for login'") or "0")
    rec["login_waiting_lines"] = waiting_count
    if waiting_count > 30:
        rec["needs_login"] = True
        log(f"  w{w}: login wall — needs manual re-login")
        alert(f"needs-login:w{w}",
              f"🔒 zr-bot worker w{w}: ZipRecruiter session lost. Open https://www.ziprecruiter.com/candidate in the worker browser (profile-{w}) and log in.")
        return

    cap_recent = int(sh(f"tail -n 400 {log_file} | grep -c 'captcha'") or "0")
    rec["captcha_recent"] = cap_recent
    if cap_recent > 8:
        log(f"  w{w}: captcha-loop ({cap_recent}) — restarting")
        restart_unit(unit, "captcha-loop")
        alert(f"captcha-loop:w{w}",
              f"🛑 zr-bot w{w}: hit {cap_recent} captcha challenges in last log window. Restarted; if this repeats, ZR may have flagged the IP.")
        return

    rss = worker_rss_mb(w)
    rec["rss_mb"] = rss
    if rss > OOM_MB:
        log(f"  w{w}: RSS {rss}MB — restarting (leak guard)")
        restart_unit(unit, f"rss-{rss}MB")
        return

    if age_s is None:
        log(f"  w{w}: no events yet, waiting")
        return
    if age_s > STALE_MIN * 60:
        log(f"  w{w}: STALE ({age_s}s) — restarting")
        restart_unit(unit, f"stale-{age_s}s")
        return

    log(f"  w{w}: OK (last event {age_s}s ago, rss {rss}MB)")

# --- Throughput check ---

def throughput_check():
    try:
        c = sqlite3.connect(DB, timeout=5)
        since = (now_utc - dt.timedelta(hours=1)).isoformat()
        n = c.execute("SELECT COUNT(*) FROM applications WHERE applied_at >= ? AND status='submitted'", (since,)).fetchone()[0]
        c.close()
    except Exception as e:
        log(f"  throughput query failed: {e}"); return
    state["global"]["submitted_last_hour"] = n
    # Only alert during active hours (6 AM – 11 PM local)
    hr = now.hour
    if 6 <= hr <= 23 and n < HOURLY_FLOOR:
        alert("throughput-low",
              f"📉 zr-bot throughput: only {n} submitted in last hour (floor: {HOURLY_FLOOR}). Workers may be starved — check /home/mikeeshattuk/zr-bot/health.json.")

# --- Main ---

def sweep_stale_claims():
    """Reclaim any 'claimed' row older than 5 min (worker crashed mid-apply)."""
    try:
        c = sqlite3.connect(DB, timeout=10)
        cutoff = (now_utc - dt.timedelta(minutes=5)).isoformat()
        cur = c.execute("UPDATE applications SET status='claim_orphan' WHERE status='claimed' AND applied_at < ?", (cutoff,))
        c.commit()
        if cur.rowcount:
            log(f"  swept {cur.rowcount} stale claimed rows -> claim_orphan")
        c.close()
        state["global"]["claim_orphans_swept"] = cur.rowcount
    except Exception as e:
        log(f"  sweep_stale_claims failed: {e}")


def main():
    log("---- selfheal pass ----")
    LOG.touch()
    for p in [LOG, ROOT / "bot.log", *(ROOT / f"worker-{w}.log" for w in WORKERS)]:
        if p.exists() and p.stat().st_size > 200*1024*1024:
            sh(f"tail -c 20971520 {p} > {p}.tmp && mv {p}.tmp {p}")
            log(f"  rotated {p.name}")
    flush_outbox()
    llm_failover_if_needed()
    disk_space_check()
    reap_orphan_chromium()
    for w in WORKERS: check_worker(w)
    sweep_stale_claims()
    throughput_check()
    HEALTH.write_text(json.dumps(state, indent=2))

if __name__ == "__main__":
    main()
