#!/home/mikeeshattuk/zr-bot/venv/bin/python3
"""One-time: reconcile today's not_recorded / claim_orphan / incomplete DB rows against ZR Applications tab.
Uses the same v4 verify logic (normalize both sides) to find each job in the tab and update DB status."""
import re, sqlite3, time, datetime as dt
from pathlib import Path
from patchright.sync_api import sync_playwright

DB = "/home/mikeeshattuk/zr-bot/applications.db"
# Reuse worker-2's logged-in profile. Worker-2 must be stopped before running this script
# (the profile dir holds a chromium lock). After running, restart it.
PROFILE = "/home/mikeeshattuk/zr-bot/profile-2"

def norm(s):
    return re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9 ]', ' ', (s or '').lower())).strip()

now = dt.datetime.now(dt.timezone.utc)
since = (now - dt.timedelta(hours=24)).isoformat()

conn = sqlite3.connect(DB, timeout=30.0)
conn.execute("PRAGMA busy_timeout=30000")
rows = conn.execute(
    "SELECT rowid, job_id, title, company, status FROM applications "
    "WHERE applied_at > ? AND status IN ('not_recorded', 'claim_orphan', 'incomplete')",
    (since,)
).fetchall()
print(f"=== reconciling {len(rows)} rows from last 24h ===")

with sync_playwright() as p:
    ctx = p.chromium.launch_persistent_context(
        user_data_dir=PROFILE,
        # headless=True trips Cloudflare bot challenge on ZR; match the worker setup (headed via DISPLAY=:99)
        headless=False, viewport={"width": 1366, "height": 900},
        args=["--disable-blink-features=AutomationControlled"],
    )
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    # Direct nav to applications tab (canonical URL). The previous saved-jobs + tab-click
    # flow broke when ZR's tab markup changed — verify read the wrong view.
    page.goto("https://www.ziprecruiter.com/candidate/my-jobs", wait_until="domcontentloaded", timeout=20000)
    # Wait until content renders, empty-state shows, or login wall appears
    try:
        page.wait_for_function(
            """() => {
                const t = (document.body.innerText || '').toLowerCase();
                return /view job details/.test(t) || /haven.t applied/.test(t) || /no applications/.test(t) || /sign in to/.test(t);
            }""",
            timeout=15000,
        )
    except Exception:
        pass
    time.sleep(2)
    # Scroll to load any lazy content. Skip the click-load-more loop — empirically the
    # /candidate/my-jobs page shows ~90 cards on first render which covers a 24h window.
    # The old load-more loop crashed the page on this URL.
    try:
        for _ in range(3):
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(1.0)
    except Exception:
        pass

    body = page.evaluate("() => document.body.innerText")
    body_n = norm(body)
    orig_chunks = re.split(r'View job details', body, flags=re.I)
    norm_chunks = body_n.split('view job details')
    print(f"  page chunks: {len(orig_chunks)}")
    if len(norm_chunks) <= 1:
        # No "View job details" separator anywhere → page didn't render apps. Bail before false-matching.
        print("  WARNING: no application cards visible on page — nothing to reconcile against")
        print("  (could be login wall, slow render, or empty apps tab — try re-running)")

    updates = {"submitted": 0, "incomplete": 0, "still_not_in_apps": 0, "unchanged": 0}
    for rid, jid, title, company, prev_status in rows:
        tk = norm(title)[:18]
        ck = norm(company)[:15]
        new_status = None
        for i, cN in enumerate(norm_chunks):
            # Skip chunk 0 — that's the page chrome BEFORE the first card. Matching it gives
            # false positives when the title/company text incidentally appears in nav widgets.
            if i == 0:
                continue
            tOk = tk and tk in cN
            cOk = ck and ck in cN
            if not (tOk and cOk):
                continue
            orig = orig_chunks[i] if i < len(orig_chunks) else ''
            if re.search(r'incomplete|your application is incomplete|continue application', orig, re.I):
                new_status = 'incomplete'
            elif re.search(r'received\s*[-—]|applied\s+\w+\s+\d', orig, re.I):
                new_status = 'submitted'
            break
        if new_status and new_status != prev_status:
            # Retry-on-lock: workers may write to the DB concurrently
            for _att in range(5):
                try:
                    conn.execute("UPDATE applications SET status=? WHERE rowid=?", (new_status, rid))
                    break
                except sqlite3.OperationalError as _ue:
                    if "locked" not in str(_ue).lower() or _att == 4:
                        raise
                    time.sleep(0.5 * (2 ** _att))
            updates[new_status] += 1
        elif new_status:
            updates['unchanged'] += 1
        else:
            updates['still_not_in_apps'] += 1

    conn.commit()
    ctx.close()

print(f"\n=== reconcile complete ===")
for k, v in updates.items():
    print(f"  {k}: {v}")

# Print final today's totals
print(f"\n=== today's status breakdown (post-reconcile) ===")
for s, n in conn.execute("SELECT status, COUNT(*) FROM applications WHERE applied_at > ? GROUP BY status ORDER BY 2 DESC", (since,)):
    print(f"  {s}: {n}")
conn.close()
