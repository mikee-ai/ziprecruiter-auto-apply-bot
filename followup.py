#!/usr/bin/env python3
"""ZipRecruiter follow-up bot.

Runs daily. For each application submitted >=5 days ago without a follow-up,
opens the job's ZR page, clicks any "Message" button, sends a templated
follow-up message, and marks the row as followed-up.

Designed to be polite and best-effort — ZR's messaging UI varies by job, so
this skips quietly when it can't find a message control.
"""

import os
import sys
import time
import random
import sqlite3
import logging
from pathlib import Path
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
import anthropic

import config

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(str(ROOT / "followup.log")), logging.StreamHandler()],
)
log = logging.getLogger("zr-followup")

LITELLM_KEY = open("/home/mikeeshattuk/litellm-proxy/.master-key").read().strip().split("=", 1)[1]
claude = anthropic.Anthropic(
    api_key=LITELLM_KEY,
    base_url="http://127.0.0.1:4000",  # DGX over Tailscale
)
RESUME_TEXT = Path(config.RESUME_PATH).read_text()

ZR_BASE = "https://www.ziprecruiter.com"
DB_PATH = config.DB_PATH


def ensure_followup_column(conn):
    cols = [r[1] for r in conn.execute("PRAGMA table_info(applications)")]
    if "followed_up_at" not in cols:
        conn.execute("ALTER TABLE applications ADD COLUMN followed_up_at TEXT")
        conn.commit()


def eligible_jobs(conn, days_old: int = 5, limit: int = 50):
    cutoff = (datetime.utcnow() - timedelta(days=days_old)).isoformat()
    rows = conn.execute(
        """SELECT job_id, title, company, applied_at FROM applications
           WHERE status='submitted'
             AND applied_at <= ?
             AND (followed_up_at IS NULL OR followed_up_at = '')
           ORDER BY applied_at ASC
           LIMIT ?""",
        (cutoff, limit),
    ).fetchall()
    return rows


def mark_followed_up(conn, job_id: str, status: str):
    conn.execute(
        "UPDATE applications SET followed_up_at=? WHERE job_id=?",
        (datetime.utcnow().isoformat() + "|" + status, job_id),
    )
    conn.commit()


def gen_followup_message(title: str, company: str) -> str:
    """One short paragraph follow-up, plain voice, no boilerplate."""
    system = f"""Write a short follow-up message to a hiring manager.
Voice: warm but professional, plain-spoken, NO 'I hope this message finds you well'.
Length: 70-110 words. One paragraph.
Goal: gently re-surface the application, restate one specific reason you're a fit, ask if they need anything from me.
Use the resume below for the specific fit reason. Do NOT fabricate.

RESUME:
{RESUME_TEXT[:2500]}
"""
    user = f"Role: {title}\nCompany: {company}\n\nWrite the follow-up message."
    try:
        resp = claude.messages.create(
            model="qwen3.6-27b-instruct",
            max_tokens=300,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        return resp.content[0].text.strip()
    except Exception as e:
        log.warning(f"claude error: {e}")
        return ""


def try_send_followup(page, title: str, company: str) -> bool:
    """On the current page, look for a Message control and send a follow-up.
    Returns True if a message was sent.
    """
    msg = gen_followup_message(title, company)
    if not msg:
        return False

    # Try several entry points to a message thread / contact employer
    candidates = [
        "button:has-text('Message')",
        "a:has-text('Message')",
        "button:has-text('Contact employer')",
        "a:has-text('Contact employer')",
        "button:has-text('Send a message')",
        "[data-testid*='message']",
    ]
    opened = False
    for sel in candidates:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=2000):
                loc.click(timeout=3000)
                time.sleep(2)
                opened = True
                break
        except Exception:
            continue
    if not opened:
        return False

    # Find the textarea
    typed = False
    for sel in ["textarea:visible", "[contenteditable='true']:visible", "[role='textbox']:visible"]:
        try:
            ta = page.locator(sel).first
            if ta.is_visible(timeout=2000):
                ta.fill(msg)
                typed = True
                break
        except Exception:
            continue
    if not typed:
        return False

    # Click Send
    for sel in [
        "button:has-text('Send Message')",
        "button:has-text('Send message')",
        "button:has-text('Send')",
        "button[type='submit']",
    ]:
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=2000):
                btn.click(timeout=3000)
                time.sleep(2)
                return True
        except Exception:
            continue
    return False


def main():
    conn = sqlite3.connect(DB_PATH)
    ensure_followup_column(conn)
    jobs = eligible_jobs(conn, days_old=5, limit=20)
    log.info(f"eligible follow-ups today: {len(jobs)}")
    if not jobs:
        return

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=config.PROFILE_DIR,
            headless=False,
            viewport={"width": 1366, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_default_timeout(15_000)

        for job_id, title, company, applied_at in jobs:
            url = f"{ZR_BASE}/jobs/{job_id}"
            log.info(f"follow-up: {title} @ {company} ({url})")
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=20_000)
                time.sleep(random.uniform(2, 4))
                ok = try_send_followup(page, title, company)
                status = "sent" if ok else "no_message_ui"
                mark_followed_up(conn, job_id, status)
                log.info(f"  -> {status}")
            except Exception as e:
                log.exception(f"failed: {e}")
                mark_followed_up(conn, job_id, "error")
            time.sleep(random.uniform(20, 40))

        ctx.close()


if __name__ == "__main__":
    main()
