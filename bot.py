#!/usr/bin/env python3
"""ZipRecruiter auto-apply bot.

Loops through KEYWORDS, searches ZipRecruiter, applies to "1-Click Apply" jobs,
uses Claude to answer screening questions, auto-submits, tracks state in SQLite.

First run: launches headed Chromium with persistent profile. You log in manually
once on whatever display the browser shows. Subsequent runs reuse the session.
"""

import os
import re
import sys
import json
import time
import random
import sqlite3
import logging
from pathlib import Path
from datetime import date, datetime, timedelta, timezone

from dotenv import load_dotenv
from patchright.sync_api import sync_playwright, Page, BrowserContext, TimeoutError as PWTimeout
import anthropic

import config

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

# ===== SWARM WORKER PARTITIONING =====
WORKER_ID = int(os.environ.get("ZR_WORKER_ID", "0"))     # 0 = single, 1..N = swarm members
WORKER_TOTAL = int(os.environ.get("ZR_WORKER_TOTAL", "1"))
WORKER_TAG = f"w{WORKER_ID}" if WORKER_ID else "solo"
# Per-worker profile dir so each can hold its own Chromium lock
if WORKER_ID:
    config.PROFILE_DIR = f"{config.PROFILE_DIR.rstrip('/')}-{WORKER_ID}"
# =====================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(config.LOG_PATH), logging.StreamHandler()],
)
log = logging.getLogger(f"zr.{WORKER_TAG}")

LITELLM_KEY = open("/home/mikeeshattuk/litellm-proxy/.master-key").read().strip().split("=", 1)[1]
claude = anthropic.Anthropic(
    api_key=LITELLM_KEY,
    base_url="http://127.0.0.1:4000",  # DGX over Tailscale
)
RESUME_TEXT = Path(config.RESUME_PATH).read_text()

# Domains that mean "this is an external ATS, ZR can't fill it" — skip fast
EXTERNAL_ATS_HOSTS = (
    "workday.com", "myworkdayjobs.com", "greenhouse.io", "lever.co",
    "smartrecruiters.com", "icims.com", "successfactors.com", "taleo.net",
    "bamboohr.com", "jobvite.com", "ashbyhq.com", "rippling.com",
    "careers-page.com", "applytojob.com", "recruitee.com", "breezy.hr",
    "gohire.io", "personio.com", "teamtailor.com",
)


# --- DB ---
def db():
    conn = sqlite3.connect(config.DB_PATH, timeout=15.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS applications (
            job_id TEXT PRIMARY KEY,
            url TEXT,
            title TEXT,
            company TEXT,
            keyword TEXT,
            status TEXT,
            applied_at TEXT,
            error TEXT
        )
    """)
    conn.commit()
    return conn


def already_seen(conn, job_id):
    """True if we've recorded this job_id AND the last attempt is either a success
    or a recent failure. Stale failures (>14 days) are eligible for retry."""
    row = conn.execute(
        "SELECT status, applied_at FROM applications WHERE job_id=? ORDER BY applied_at DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    if not row:
        return False
    status, applied_at = row[0], row[1]
    # Successes (submitted) and permanent skips: never re-try
    if status in ("submitted", "already_applied", "external_ats"):
        return True
    # Recent failures: skip for now. Stale failures: allow retry.
    from datetime import timedelta
    try:
        last = datetime.fromisoformat(applied_at)
    except Exception:
        return True
    return (datetime.utcnow() - last) < timedelta(days=14)


def is_company_blacklisted(conn, company: str) -> bool:
    """Skip companies with >=3 failures and 0 submitted in last 7 days.
    Self-improvement: don't waste time on broken apply flows.
    """
    if not company:
        return False
    from datetime import timedelta
    since = (datetime.utcnow() - timedelta(days=7)).isoformat()
    row = conn.execute(
        """SELECT
              SUM(CASE WHEN status='submitted' THEN 1 ELSE 0 END) AS subs,
              SUM(CASE WHEN status IN ('stuck','too_many_steps','no_apply_button','apply_no_modal','card_click_failed','apply_click_failed','captcha_blocked','error') THEN 1 ELSE 0 END) AS fails
           FROM applications
           WHERE company=? AND applied_at > ?""",
        (company, since),
    ).fetchone()
    if not row:
        return False
    subs, fails = row[0] or 0, row[1] or 0
    return subs == 0 and fails >= 3


def record(conn, job_id, url, title, company, keyword, status, error=""):
    # Retry-on-lock: selfheal sweeps + the other worker can contend with this write.
    # The busy_timeout=15000 already gives us 15s per attempt; this adds outer retries
    # with backoff so a momentary contention doesn't take down the worker.
    last_err = None
    for attempt in range(5):
        try:
            conn.execute(
                """INSERT OR REPLACE INTO applications
                   (job_id, url, title, company, keyword, status, applied_at, error)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (job_id, url, title, company, keyword, status,
                 datetime.utcnow().isoformat(), error),
            )
            conn.commit()
            return
        except sqlite3.OperationalError as e:
            last_err = e
            if "locked" not in str(e).lower():
                raise
            time.sleep(0.5 * (2 ** attempt))  # 0.5s, 1s, 2s, 4s, 8s
    raise last_err


def applied_today(conn):
    today = date.today().isoformat()
    cur = conn.execute(
        "SELECT COUNT(*) FROM applications "
        "WHERE substr(applied_at,1,10)=? AND status='submitted'",
        (today,),
    )
    return cur.fetchone()[0]


# --- Claude ---
def claude_cover_letter(job_title: str, company: str, job_desc: str) -> str:
    """Generate a tailored 3-paragraph cover letter via Claude."""
    system = f"""You are writing a focused cover letter for Mikee Shattuck applying to a specific job.
Voice: confident, plain-spoken, no corporate filler, no "I am writing to apply for..." opener.
Length: 3 short paragraphs, 200-280 words total.
Structure:
  1. Specific hook tied to the role/company - what caught your eye
  2. 2-3 concrete results from the resume that map to the role's needs
  3. Brief close with a clear call to talk

RESUME:
{RESUME_TEXT[:3500]}

Use only facts from the resume. Do not fabricate companies, metrics, or credentials.
"""
    user = f"Write a cover letter for:\nRole: {job_title}\nCompany: {company}\n\nJob description (excerpt):\n{job_desc[:1500]}"
    try:
        resp = claude.messages.create(
            model="qwen3.6-27b-instruct",
            max_tokens=600,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        return resp.content[0].text.strip()
    except Exception as e:
        log.warning(f"cover-letter claude error: {e}")
        return ""


def claude_answer(question: str, choices=None, job_title="", job_desc=""):
    """Generate an answer to a screening question."""
    system = f"""You are answering job application screening questions for Mikee Shattuck.
PROFILE FACTS (use these directly when relevant):
- 14 years professional experience
- Senior Media Buyer / AI Systems Architect / Founder of Mikee AI
- Located in Winter Garden, FL (open to fully remote roles only)
- Authorized to work in the US, no sponsorship needed, US citizen
- Years of experience with media buying / paid ads: 14
- Years of experience with AI/ML, automation, RAG, LLMs: 3+
- Years of experience with Python/JavaScript/full-stack: 10+
- Comfortable salary range: $120k-$200k base depending on role
- Available to start: immediately

RESUME:
{RESUME_TEXT[:4000]}

RULES:
- Answer concisely and professionally.
- If the question asks for years of experience, give a single number that matches the resume (round up where reasonable).
- If asked about willingness to relocate, answer NO (remote only).
- If asked about sponsorship, answer NO.
- If asked yes/no questions, answer with just "Yes" or "No".
- If asked for salary, say "$150,000" or a reasonable equivalent for the role's level.
- If multiple-choice, return EXACTLY one of the provided choices verbatim.
- If text/essay, keep responses under 3 sentences.
- Never make up credentials not in the resume."""
    user = f"Job title: {job_title}\nJob description (truncated): {job_desc[:600]}\n\nQuestion: {question}"
    if choices:
        user += f"\n\nValid choices: {choices}\nReturn EXACTLY one of these verbatim."
    try:
        resp = claude.messages.create(
            model="qwen3.6-27b-instruct",
            max_tokens=200,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        return resp.content[0].text.strip()
    except Exception as e:
        log.warning(f"claude error: {e}")
        return ""


# --- ZR helpers ---
ZR_BASE = "https://www.ziprecruiter.com"


def is_logged_in(page: Page) -> bool:
    """Logged-in heuristic: URL is on ZR but NOT a login/signup/landing page,
    OR a candidate-area cookie/element is present."""
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15_000)
    except PWTimeout:
        pass
    url = (page.url or "").lower()
    # If we got bounced away from ZR entirely, not logged in
    if "ziprecruiter.com" not in url:
        return False
    # Login/signup landing pages = not logged in
    bad_paths = ("/login", "/signin", "/sign-in", "/register", "/sign-up", "/signup",
                 "/landing", "/welcome", "/onboard", "/auth")
    if any(p in url for p in bad_paths):
        return False
    # /candidate area or /jobs page after login
    if "/candidate" in url or "/jobs" in url or "/profile" in url:
        return True
    # Element-based fallback
    indicators = [
        "[data-testid*='AccountMenu' i]",
        "[data-testid*='UserMenu' i]",
        "a[href*='/candidate/profile']",
        "a[href*='/candidate/dashboard']",
        "a[href*='logout']",
        "img[alt*='profile' i]",
    ]
    for sel in indicators:
        try:
            if page.locator(sel).first.is_visible(timeout=1500):
                return True
        except Exception:
            continue
    return False


def search_url(keyword: str, location: str = config.LOCATION, page_num: int = 1) -> str:
    from urllib.parse import urlencode, quote
    qs = urlencode({
        "search": keyword,
        "location": location,
        "page": page_num,
        "refine_by_employment": "employment_type:all",
        "refine_by_apply_type": "1",  # 1-Click Apply only — cuts external_ats churn
    })
    return f"{ZR_BASE}/jobs-search?{qs}"


NON_US_COUNTRIES = (
    "canada", "india", "united kingdom", "uk,", "england", "scotland",
    "ireland", "australia", "new zealand", "germany", "france", "spain",
    "italy", "netherlands", "philippines", "singapore", "hong kong",
    "china", "japan", "south korea", "mexico", "brazil", "argentina",
    "south africa", "nigeria", "kenya", "egypt", "uae", "dubai",
    "pakistan", "bangladesh", "indonesia", "malaysia", "thailand",
    "vietnam", "poland", "ukraine", "romania", "bulgaria",
)


def card_is_us(card) -> bool:
    """Inspect the card's visible text. Reject if it contains a non-US country marker."""
    try:
        text = (card.inner_text(timeout=1500) or "").lower()
    except Exception:
        return True  # default to allow if we can't read
    for c in NON_US_COUNTRIES:
        if c in text:
            return False
    return True


def collect_job_cards(page: Page):
    """Return list of (job_id, locator, title, company) for visible job cards.

    ZR uses a two-pane layout: cards live in <article id='job-card-XXX'>,
    clicking opens details in the right pane. Skip non-US jobs at this stage.
    """
    out = []
    try:
        page.wait_for_selector("article[id^='job-card-']", timeout=20_000)
    except PWTimeout:
        return out
    cards = page.locator("article[id^='job-card-']").all()
    for c in cards[:50]:
        try:
            cid = c.get_attribute("id") or ""
            if not cid.startswith("job-card-"):
                continue
            job_id = cid[len("job-card-"):]
            if not card_is_us(c):
                continue  # skip non-US listings
            # Pre-filter: only attempt cards that show "1-Click Apply" / "Quick Apply" badge.
            # ZR's URL refine_by_apply_type filter is unreliable; check the card text instead.
            try:
                card_text = (c.inner_text(timeout=1200) or "").lower()
            except Exception:
                card_text = ""
            if not ("1-click apply" in card_text or "quick apply" in card_text):
                continue  # skip — would be external_ats most of the time
            try:
                title = (c.locator("h2").first.inner_text(timeout=1500) or "").strip()
            except Exception:
                title = ""
            try:
                company = (c.locator("[data-testid='job-card-company']").first.inner_text(timeout=1500) or "").strip()
            except Exception:
                company = ""
            out.append((job_id, c, title, company))
        except Exception:
            continue
    return out


def has_quick_apply(card_or_page) -> bool:
    text = ""
    try:
        text = (card_or_page.inner_text(timeout=2000) or "").lower()
    except Exception:
        pass
    return "1-click apply" in text or "quick apply" in text or "apply now" in text


def safely_click(page: Page, selector_list, timeout=4000):
    for sel in selector_list:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=timeout):
                try:
                    loc.scroll_into_view_if_needed(timeout=1500)
                except Exception:
                    pass
                try:
                    loc.click(timeout=timeout)
                except Exception:
                    # Fallback to JS click if normal click fails
                    loc.evaluate("el => el.click()")
                return True
        except Exception:
            continue
    return False


def click_button_by_text(page: Page, texts, timeout=4000):
    """Find button by descendant text (case-insensitive) and click. Returns True on success."""
    for t in texts:
        # Try Playwright's getByRole-style first
        try:
            loc = page.get_by_role("button", name=re.compile(rf"^\s*{re.escape(t)}\s*$", re.I)).first
            if loc.is_visible(timeout=timeout):
                try:
                    loc.scroll_into_view_if_needed(timeout=1500)
                except Exception:
                    pass
                try:
                    loc.click(timeout=timeout)
                except Exception:
                    loc.evaluate("el => el.click()")
                return True
        except Exception:
            pass
        # Fallback: find any button whose innerText starts with the target (case-insensitive)
        try:
            handle = page.evaluate_handle(
                """t => {
                    const btns = Array.from(document.querySelectorAll('button, [role=\"button\"]'));
                    const target = t.trim().toLowerCase();
                    for (const b of btns) {
                        if (b.disabled) continue;
                        if (b.getAttribute('aria-disabled') === 'true') continue;
                        const txt = (b.innerText || b.textContent || b.getAttribute('aria-label') || '').trim().toLowerCase();
                        if (txt === target || txt.startsWith(target) || txt.includes(target)) {
                            const r = b.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0) return b;
                        }
                    }
                    return null;
                }""",
                t,
            )
            if handle:
                el = handle.as_element()
                if el:
                    try:
                        el.scroll_into_view_if_needed(timeout=1500)
                    except Exception:
                        pass
                    try:
                        el.click(timeout=timeout)
                    except Exception:
                        el.evaluate("el => el.click()")
                    return True
        except Exception:
            continue
    return False


def fill_known_field(page: Page, label_match, value):
    """Try to fill a labeled field (case-insensitive partial match)."""
    label_lower = label_match.lower()
    selectors = [
        f"input[placeholder*='{label_match}' i]",
        f"input[name*='{label_lower}']",
        f"input[id*='{label_lower}']",
        f"textarea[name*='{label_lower}']",
    ]
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=1500):
                loc.fill(str(value))
                return True
        except Exception:
            continue
    return False


def detect_captcha(page: Page) -> bool:
    """Return True if the page has any captcha challenge visible."""
    try:
        for f in page.frames:
            if "challenges.cloudflare.com" in f.url or "hcaptcha" in f.url or "recaptcha" in f.url:
                return True
        if page.locator("iframe[src*='captcha']").count() > 0:
            return True
        body = (page.content() or "").lower()
        return "verify you are human" in body or "are you a robot" in body
    except Exception:
        return False


def fill_screening_form(page: Page, job_title: str, job_desc: str, company: str = ""):
    """Fill any labeled inputs/radios/selects/textareas using Claude for unknowns."""
    # Standard fields first
    field_map = [
        (["phone"], config.PROFILE["phone_formatted"]),
        (["first name", "firstname"], config.PROFILE["first_name"]),
        (["last name", "lastname"], config.PROFILE["last_name"]),
        (["email"], config.PROFILE["email"]),
        (["city"], config.PROFILE["city"]),
        (["state"], config.PROFILE["state"]),
        (["zip", "postal"], config.PROFILE["zip"]),
        (["linkedin"], config.PROFILE["linkedin"]),
    ]
    for matches, val in field_map:
        for m in matches:
            if fill_known_field(page, m, val):
                break

    # 1) RADIO BUTTON GROUPS — find via fieldset/legend or grouped radios
    try:
        radio_groups = page.evaluate("""
            () => {
                const groups = {};
                const radios = Array.from(document.querySelectorAll('input[type="radio"]'));
                for (const r of radios) {
                    if (r.offsetWidth === 0 || r.offsetHeight === 0) continue;
                    const name = r.name || r.id || '';
                    if (!name) continue;
                    if (!groups[name]) groups[name] = { name, options: [], questionText: '' };
                    let lab = '';
                    if (r.id) {
                        const l = document.querySelector(`label[for="${CSS.escape(r.id)}"]`);
                        if (l) lab = l.innerText.trim();
                    }
                    if (!lab) {
                        const parentLab = r.closest('label');
                        if (parentLab) lab = parentLab.innerText.trim();
                    }
                    groups[name].options.push({ value: r.value, label: lab, id: r.id, checked: r.checked });
                    // question text: nearest preceding heading or paragraph or legend
                    if (!groups[name].questionText) {
                        const fs = r.closest('fieldset');
                        if (fs) {
                            const lg = fs.querySelector('legend');
                            if (lg) groups[name].questionText = lg.innerText.trim();
                        }
                        if (!groups[name].questionText) {
                            // walk up looking for a sibling p/h with text
                            let cur = r.parentElement;
                            for (let i = 0; i < 6 && cur; i++) {
                                const txt = Array.from(cur.querySelectorAll('p, h2, h3, h4, label')).map(e => e.innerText.trim()).filter(t => t.length > 8 && !['yes','no'].includes(t.toLowerCase()))[0];
                                if (txt) { groups[name].questionText = txt; break; }
                                cur = cur.parentElement;
                            }
                        }
                    }
                }
                return Object.values(groups);
            }
        """)
        for g in radio_groups or []:
            if any(o.get("checked") for o in g["options"]):
                continue
            q = g.get("questionText") or g["name"]
            choices = [o["label"] or o["value"] for o in g["options"]]
            ans = claude_answer(q, choices=choices, job_title=job_title, job_desc=job_desc)
            # Match answer to one of the options
            picked = None
            for o in g["options"]:
                lab_l = (o["label"] or o["value"] or "").lower()
                if ans.lower() == lab_l or ans.lower() in lab_l or lab_l in ans.lower():
                    picked = o
                    break
            if picked and picked.get("id"):
                try:
                    page.locator(f"#{picked['id']}").check(force=True, timeout=1500)
                except Exception:
                    try:
                        # Fallback: click the label
                        page.locator(f"label[for='{picked['id']}']").click(timeout=1500)
                    except Exception:
                        pass
            time.sleep(random.uniform(0.3, 0.8))
    except Exception as e:
        log.debug(f"radio group fill skipped: {e}")

    # 2a) Look for cover-letter / "why are you a good fit" / "tell us about yourself" textareas
    cover_letter_text = None
    try:
        textareas = page.locator("textarea:visible").all()
        cover_re = re.compile(r"cover ?letter|why .*(fit|interested|apply)|tell us about yourself|in a few sentences|why should we|additional (info|comments)", re.I)
        for ta in textareas[:8]:
            try:
                if ta.input_value():
                    continue  # already filled
                # Find an associated label or placeholder
                hint = (ta.get_attribute("placeholder") or "")
                ta_id = ta.get_attribute("id") or ""
                if ta_id:
                    try:
                        lab = page.locator(f"label[for='{ta_id}']").first.inner_text(timeout=800)
                        hint = (hint + " " + lab).strip()
                    except Exception:
                        pass
                if cover_re.search(hint or ""):
                    if cover_letter_text is None:
                        cover_letter_text = claude_cover_letter(job_title, company, job_desc)
                    if cover_letter_text:
                        ta.fill(cover_letter_text)
                        time.sleep(random.uniform(0.5, 1.2))
            except Exception:
                continue
    except Exception as e:
        log.debug(f"cover letter step skipped: {e}")

    # 2b) Inputs/textareas/selects via labels
    questions = page.locator("label:visible").all()
    for label in questions[:30]:
        try:
            text = (label.inner_text(timeout=1000) or "").strip()
            if not text or len(text) < 5:
                continue
            for_attr = label.get_attribute("for")
            target = None
            if for_attr:
                target = page.locator(f"#{for_attr}").first
            else:
                target = label.locator("xpath=following::input[1] | xpath=following::textarea[1] | xpath=following::select[1]").first
            if not target or not target.is_visible(timeout=500):
                continue
            tag = target.evaluate("el => el.tagName.toLowerCase()")
            try:
                input_type = (target.get_attribute("type") or "").lower() if tag == "input" else ""
            except Exception:
                input_type = ""
            # Skip radios (handled above), checkboxes, and file inputs
            if input_type in ("radio", "checkbox", "file", "submit", "button"):
                continue
            current_val = ""
            try:
                if tag in ("input", "textarea"):
                    current_val = target.input_value()
            except Exception:
                pass
            if current_val:
                continue

            if tag == "select":
                options = [o.strip() for o in target.locator("option").all_inner_texts() if o.strip()]
                ans = claude_answer(text, choices=options, job_title=job_title, job_desc=job_desc)
                for opt in options:
                    if ans.lower() == opt.lower() or ans.lower() in opt.lower() or opt.lower() in ans.lower():
                        try:
                            target.select_option(label=opt)
                        except Exception:
                            pass
                        break
            else:
                ans = claude_answer(text, job_title=job_title, job_desc=job_desc)
                if ans:
                    try:
                        target.fill(ans)
                    except Exception:
                        pass
            time.sleep(random.uniform(0.3, 0.8))
        except Exception as e:
            log.debug(f"label fill skipped: {e}")
            continue
    return True


def verify_apply_via_applications_tab(page, title, company):
    """Navigate to ZR Applications tab and return the real status for this job.
    Returns dict: {status: submitted|incomplete|not_in_apps|verify_error, ctx: str}.

    ZR's apply flow often closes the modal after step 1 even when the form is multi-step.
    The bot's logic can't distinguish a real 1-step submit from a half-finished multi-step.
    ZR's Applications tab is ground truth: "Received/Applied" = real submit, "Incomplete" = draft only.
    """
    try:
        # Direct nav to the Applications tab. The previous flow (saved-jobs + JS click on the
        # "Applications" tab) silently broke when ZR changed the tab markup — verify then read
        # the Saved view and could never confirm a submit. Direct URL bypasses that.
        nav_ok = False
        try:
            page.goto("https://www.ziprecruiter.com/candidate/my-jobs", wait_until="domcontentloaded", timeout=20000)
            nav_ok = True
        except Exception:
            pass
        if not nav_ok:
            # Fallback to the old path so we never regress below previous behavior
            page.goto("https://www.ziprecruiter.com/candidate/saved-jobs", wait_until="domcontentloaded", timeout=15000)
            time.sleep(2.0)
            try:
                page.evaluate("""() => {
                    const els = Array.from(document.querySelectorAll('button, a, [role=\"tab\"]'));
                    for (const e of els) {
                        if (/^applications$/i.test((e.textContent || '').trim())) { e.click(); return; }
                    }
                }""")
            except Exception:
                pass
        # Wait until apps content renders, an empty-state shows, or login wall appears
        try:
            page.wait_for_function(
                """() => {
                    const t = (document.body.innerText || '').toLowerCase();
                    return /view job details/.test(t) || /haven.t applied/.test(t) || /no applications/.test(t) || /sign in to/.test(t);
                }""",
                timeout=10000,
            )
        except Exception:
            pass
        time.sleep(1.5)
        # Detect login wall — verify can't run if we're booted out
        try:
            quick = (page.evaluate("() => (document.body.innerText || '').toLowerCase()") or '')
            if 'sign in to' in quick[:600] and 'view job details' not in quick:
                return {'status': 'verify_error', 'error': 'login wall'}
        except Exception:
            pass
        # TEXT-SPLIT match v4: normalize BOTH keys AND chunk identically before comparing.
        # Previous version normalized only the keys (collapsing -,&,, to space) but the chunk
        # kept its hyphens, so "pop up talent" never matched "pop-up talent". Fixed.
        result = page.evaluate("""(args) => {
            const norm = s => (s || '').toLowerCase().replace(/[^a-z0-9 ]/g, ' ').replace(/\\s+/g, ' ').trim();
            const body = (document.body.innerText || '');
            const bodyN = norm(body);
            const titleKey = norm(args.title || '').slice(0, 30);
            const companyKey = norm(args.company || '').slice(0, 25);
            if (!titleKey && !companyKey) return {status: 'not_in_apps', ctx: '(no keys)'};
            // Split the NORMALIZED body on "view job details"
            const chunks = bodyN.split('view job details');
            // Keep originals too for status text matching
            const origChunks = body.split(/View job details/i);
            for (let i = 0; i < chunks.length; i++) {
                const cN = chunks[i];
                const titleOk = titleKey ? cN.includes(titleKey.slice(0, 18)) : true;
                const companyOk = companyKey ? cN.includes(companyKey.slice(0, 15)) : true;
                if (!titleOk || !companyOk) continue;
                const orig = origChunks[i] || '';
                if (/incomplete|your application is incomplete|continue application/i.test(orig)) {
                    return {status: 'incomplete', ctx: orig.slice(0, 250)};
                }
                if (/received\s*[-—]|applied\s+\w+\s+\d/i.test(orig)) {
                    return {status: 'submitted', ctx: orig.slice(0, 250)};
                }
                return {status: 'card_unknown', ctx: orig.slice(0, 250)};
            }
            return {status: 'not_in_apps', ctx: '(no chunk matched title+company)'};
        }""", {'title': title, 'company': company})
        return result
    except Exception as e:
        return {'status': 'verify_error', 'error': str(e)[:100]}


def attempt_apply(page: Page, card_locator, job_id: str, title: str, company: str, keyword: str, conn):
    """Click the card to open details in right pane, then click 1-Click Apply, fill, submit."""
    log.info(f"applying: {title} @ {company} (id={job_id})")

    # Click the card's "View" button (which actually triggers details load)
    try:
        card_locator.scroll_into_view_if_needed(timeout=2000)
    except Exception:
        pass
    clicked = False
    # Try the aria-label="View ..." button first
    try:
        view_btn = card_locator.locator("button[aria-label^='View']").first
        if view_btn.is_visible(timeout=2000):
            view_btn.click(timeout=4000)
            clicked = True
    except Exception:
        pass
    if not clicked:
        try:
            card_locator.click(timeout=4000)
            clicked = True
        except Exception:
            try:
                card_locator.evaluate("el => el.click()")
                clicked = True
            except Exception:
                pass
    if not clicked:
        return "card_click_failed"

    # Detect external ATS redirect button — skip fast, those forms aren't fillable by us
    try:
        ext_link = page.evaluate(
            """(hosts) => {
                const links = Array.from(document.querySelectorAll('a[href]'));
                for (const a of links) {
                    if (a.offsetWidth === 0 || a.offsetHeight === 0) continue;
                    const txt = (a.innerText || '').toLowerCase();
                    if (!/apply|application/.test(txt)) continue;
                    try {
                        const u = new URL(a.href);
                        for (const h of hosts) {
                            if (u.hostname.endsWith(h)) return u.hostname;
                        }
                    } catch (e) {}
                }
                return null;
            }""",
            list(EXTERNAL_ATS_HOSTS),
        )
        if ext_link:
            log.info(f"  external ATS detected ({ext_link}) — skip")
            return "external_ats"
    except Exception:
        pass

    # First, detect if this job has already been applied to (ZR shows "Applied" badge)
    try:
        already_applied_visible = page.evaluate("""
            () => {
                const re = /^(applied|application submitted|application sent|you applied)$/i;
                const els = Array.from(document.querySelectorAll('button, span, div, a, p'));
                for (const e of els) {
                    if (e.offsetWidth === 0 || e.offsetHeight === 0) continue;
                    const t = (e.innerText || e.textContent || '').trim();
                    if (re.test(t)) return true;
                }
                return false;
            }
        """)
        if already_applied_visible:
            return "already_applied"
    except Exception:
        pass

    # Wait for an apply button OR the details pane to populate
    apply_btn = None
    apply_re = re.compile(r"1-?Click Apply|Quick Apply|Apply Now|Continue Application|Continue applying|Easy Apply|^Apply$", re.I)
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            cand = page.get_by_role("button", name=apply_re).first
            if cand.is_visible(timeout=800):
                apply_btn = cand
                break
        except Exception:
            pass
        # Also try a JS scan for any visible button matching apply text
        try:
            handle = page.evaluate_handle(
                """() => {
                    const re = /1-?Click Apply|Quick Apply|Apply Now|Continue Application|Continue applying|Easy Apply|^Apply$/i;
                    const btns = Array.from(document.querySelectorAll('button, a, [role="button"]'));
                    for (const b of btns) {
                        if (b.disabled) continue;
                        const t = (b.innerText || b.textContent || '').trim();
                        if (re.test(t)) {
                            const r = b.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0) return b;
                        }
                    }
                    return null;
                }"""
            )
            el = handle.as_element() if handle else None
            if el:
                apply_btn = el
                break
        except Exception:
            pass
        time.sleep(1)
    # Save a debug screenshot if we couldnt find apply button
    if not apply_btn:
        try:
            snap_dir = Path("/home/mikeeshattuk/zr-bot/screenshots")
            snap_dir.mkdir(exist_ok=True)
            existing = len(list(snap_dir.glob("noapply_*.png")))
            if existing < 3:
                stub = f"noapply_{existing}_{job_id[:10]}"
                page.screenshot(path=str(snap_dir / f"{stub}.png"), full_page=True)
                (snap_dir / f"{stub}.html").write_text(page.content() or "")
                log.info(f"  saved no_apply snapshot: {stub}")
        except Exception as e:
            log.debug(f"snapshot failed: {e}")

    if detect_captcha(page):
        log.warning("captcha on details — pausing 60s, then bailing")
        time.sleep(60)
        return "captcha_blocked"

    # Job description from right pane
    try:
        job_desc = page.locator("[data-testid='job-details-scroll-container']").first.inner_text(timeout=3000)
    except Exception:
        job_desc = ""

    if not apply_btn:
        return "no_apply_button"

    # Click the apply button
    try:
        apply_btn.scroll_into_view_if_needed(timeout=1500)
    except Exception:
        pass
    try:
        apply_btn.click(timeout=4000)
    except Exception:
        try:
            apply_btn.evaluate("el => el.click()")
        except Exception:
            return "apply_click_failed"

    # Snapshot state before clicking apply so we can detect "nothing happened"
    try:
        pre_pages = len(page.context.pages)
        pre_url = page.url
    except Exception:
        pre_pages, pre_url = 1, ""
    # Wait briefly for SOMETHING to change after the apply click
    apply_opened = False
    deadline = time.time() + 5.0
    while time.time() < deadline:
        # New tab/window opened? (often = external ATS redirect)
        try:
            if len(page.context.pages) > pre_pages:
                log.info("  apply click opened a new tab — treating as external_ats")
                # Close the extra tab to keep things tidy
                try:
                    for p in page.context.pages:
                        if p is not page:
                            p.close()
                except Exception:
                    pass
                return "external_ats"
        except Exception:
            pass
        # URL changed to an apply-flow path?
        try:
            cur = (page.url or "").lower()
            if any(p in cur for p in ("/apply", "/application", "/candidate/apply")):
                apply_opened = True
                break
        except Exception:
            pass
        # New apply-form-shaped dialog? (one that has form inputs or screening text)
        try:
            has_form = page.evaluate(
                """() => {
                    const dialogs = document.querySelectorAll('[role=\"dialog\"], dialog, [aria-modal=\"true\"]');
                    for (const d of dialogs) {
                        if (!(d.offsetWidth > 0 && d.offsetHeight > 0)) continue;
                        // Skip the account menu (small width) - real apply modal is wider
                        if (d.querySelector('a[href*=\"logout\"], a[href*=\"signout\"]')) continue;
                        // Real apply modals have form fields, screening text, or specific buttons
                        const hasInput = d.querySelector('input:not([type=\"hidden\"]), textarea, select');
                        const txt = (d.innerText || '').toLowerCase();
                        const hasApplyText = /continue application|submit application|screening|cover letter|application question|resume|why are you/.test(txt);
                        if (hasInput || hasApplyText) return true;
                    }
                    return false;
                }"""
            )
            if has_form:
                apply_opened = True
                break
        except Exception:
            pass
        time.sleep(0.4)
    if not apply_opened:
        log.info("  apply click did not open a real modal/redirect — skip")
        return "apply_no_modal"
    time.sleep(random.uniform(0.5, 1.5))
    # Debug: snapshot post-apply-click DOM and screenshot for first few attempts
    try:
        snap_dir = Path("/home/mikeeshattuk/zr-bot/screenshots")
        snap_dir.mkdir(exist_ok=True)
        existing = len(list(snap_dir.glob("apply_*.html")))
        if existing < 30:
            stub = f"apply_{existing}_{job_id[:10]}"
            page.screenshot(path=str(snap_dir / f"{stub}.png"), full_page=True)
            (snap_dir / f"{stub}.html").write_text(page.content() or "")
            log.info(f"  saved debug snapshot: {stub}")
    except Exception as e:
        log.debug(f"snapshot save failed: {e}")

    # If apply opens a modal or new page, fill and submit
    MAX_STEPS = 6
    ADVANCE_RE = (
        r"continue application|submit application|continue|submit|save (and|&) continue|"
        r"next|proceed|send application|send"
    )
    for step in range(1, MAX_STEPS + 1):
        log.info(f"  step {step}/{MAX_STEPS}")
        # Wait up to 6s for any plausible CTA to render this step
        try:
            page.wait_for_function(
                """re => {
                    const r = new RegExp(re, 'i');
                    const btns = document.querySelectorAll('button, [role=\"button\"]');
                    for (const b of btns) {
                        if (b.disabled) continue;
                        if (b.getAttribute('aria-disabled') === 'true') continue;
                        const t = (b.innerText || b.textContent || b.getAttribute('aria-label') || '').trim();
                        if (r.test(t)) {
                            const rect = b.getBoundingClientRect();
                            if (rect.width > 0 && rect.height > 0) return true;
                        }
                    }
                    return false;
                }""",
                arg=ADVANCE_RE,
                timeout=3000,
            )
        except Exception:
            log.info(f"  no CTA visible after 3s wait at step {step}")
        if detect_captcha(page):
            log.warning("captcha during apply — bailing on this job")
            return "captcha_blocked"

        # Look for submit-final FIRST (use both has-text and JS-fallback by text)
        if click_button_by_text(page, ["Submit Application", "Submit application", "Send Application", "Send application", "Submit"], timeout=4000):
            log.info(f"  clicked submit on step {step}")
            time.sleep(random.uniform(2, 4))
            try:
                body = (page.content() or "").lower()
                if any(s in body for s in [
                    "application submitted", "thank you for applying",
                    "we've sent", "application sent", "successfully applied",
                ]):
                    log.info("  -> success page detected")
            except Exception:
                pass
            return "submitted"

        # Otherwise fill what we can
        fill_screening_form(page, title, job_desc, company=company)

        # Try advance to next step
        if click_button_by_text(page, ["Continue Application", "Submit Application", "Save and Continue", "Save & Continue", "Continue", "Proceed", "Next"], timeout=4000):
            log.info(f"  advanced past step {step}")
            time.sleep(random.uniform(2, 4))
            # After advance: detect "modal closed" (i.e., we're back on search/job page)
            try:
                modal_visible = page.locator("[role='dialog'], dialog, [aria-modal='true']").first.is_visible(timeout=1500)
            except Exception:
                modal_visible = False
            if not modal_visible:
                # Look for success indicators
                try:
                    body = (page.content() or "").lower()
                    success_markers = ["application submitted", "thank you for applying",
                                       "we've sent", "application sent", "successfully applied",
                                       "your application has been", "application received",
                                       "received - "]
                    if any(s in body for s in success_markers):
                        log.info("  modal closed + success marker — submitted")
                        return "submitted"
                    # If the page now shows "Continue Application" anywhere, this is INCOMPLETE
                    # (ZR keeps the half-finished form in Drafts/Applications tab as "incomplete")
                    if "continue application" in body or "your application is incomplete" in body:
                        log.info("  modal closed but page shows 'Continue Application' — INCOMPLETE")
                        return "incomplete"
                except Exception:
                    pass
                # Modal gone without success marker AND without incomplete marker — ambiguous.
                # Be conservative: do NOT claim success. Mark as incomplete so we know to look.
                log.info("  modal closed without success marker — ambiguous, marking incomplete")
                return "incomplete"
            continue

        # No advance — last-resort try Apply / Submit (some 1-step forms)
        if click_button_by_text(page, ["Apply", "Submit", "Confirm", "Finalize", "Send"], timeout=2000):
            log.info(f"  clicked apply/submit fallback on step {step}")
            time.sleep(random.uniform(2, 4))
            return "submitted"
        log.info(f"  no advance/submit found at step {step} — stuck")
        # Save debug snapshot so we can inspect the stuck modal later (rolling cap 30)
        try:
            snap_dir = Path("/home/mikeeshattuk/zr-bot/screenshots")
            snap_dir.mkdir(exist_ok=True)
            stuck_files = sorted(snap_dir.glob("stuck_*.html"))
            if len(stuck_files) >= 30:
                for old in stuck_files[:-29]:
                    old.unlink(missing_ok=True)
                    png = old.with_suffix(".png")
                    if png.exists(): png.unlink(missing_ok=True)
            stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%S")
            stub = f"stuck_{stamp}_{job_id[:10]}"
            page.screenshot(path=str(snap_dir / f"{stub}.png"), full_page=True)
            (snap_dir / f"{stub}.html").write_text(page.content() or "")
            log.info(f"  saved stuck snapshot: {stub}")
        except Exception as e:
            log.debug(f"stuck snapshot failed: {e}")
        return "stuck"

    return "too_many_steps"


def run():
    conn = db()
    n_today = applied_today(conn)
    if n_today >= config.DAILY_CAP:
        log.info(f"daily cap reached ({n_today}/{config.DAILY_CAP}). exiting.")
        return

    with sync_playwright() as p:
        ctx: BrowserContext = p.chromium.launch_persistent_context(
            user_data_dir=config.PROFILE_DIR,
            headless=False,
            viewport={"width": 1366, "height": 900},
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-quic",
                "--dns-prefetch-disable",
                "--disable-features=AsyncDns",
            ],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_default_timeout(20_000)

        # Login check — poll up to 15 min for user to log in.
        # Retry the initial nav up to 3 times so a single DNS/network blip doesn't take the worker down.
        for _attempt in range(3):
            try:
                page.goto(f"{ZR_BASE}/candidate", wait_until="domcontentloaded", timeout=20000)
                break
            except Exception as _e:
                if _attempt == 2:
                    raise
                log.warning(f"initial candidate goto failed (attempt {_attempt+1}): {str(_e)[:120]}; retrying in 5s")
                time.sleep(5)
        deadline = time.time() + 14400  # 4 hours
        last_log = 0
        while not is_logged_in(page):
            now = time.time()
            if now > deadline:
                log.error("login wait expired (15 min). exiting.")
                ctx.close()
                return
            if now - last_log > 30:
                try:
                    cur_url = page.url
                except Exception:
                    cur_url = "(unknown)"
                log.warning(f"waiting for login... current URL: {cur_url}")
                last_log = now
            time.sleep(5)
        log.info("logged in OK.")

        # Main loop: rotate keywords (shuffled each pass), paginate, apply
        all_kw = list(config.KEYWORDS)
        if WORKER_TOTAL > 1:
            # Take a deterministic slice by worker_id, then shuffle within the slice
            keywords_this_pass = [k for i, k in enumerate(all_kw) if (i % WORKER_TOTAL) == ((WORKER_ID - 1) % WORKER_TOTAL)]
        else:
            keywords_this_pass = all_kw
        random.shuffle(keywords_this_pass)
        log.info(f"keyword order this pass: {keywords_this_pass}")
        for kw in keywords_this_pass:
            n_today = applied_today(conn)
            if n_today >= config.DAILY_CAP:
                log.info(f"hit daily cap during run: {n_today}.")
                break

            log.info(f"== keyword: {kw} ==")
            for pn in range(1, config.SEARCH_PAGE_MAX + 1):
                if applied_today(conn) >= config.DAILY_CAP:
                    break
                surl = search_url(kw, page_num=pn)
                log.info(f"goto {surl}")
                try:
                    page.goto(surl, wait_until="domcontentloaded", timeout=30_000)
                except Exception as e:
                    log.warning(f"goto failed: {e}")
                log.info(f"  url after goto: {page.url}")
                # Wait for either job content or the page to settle
                try:
                    page.wait_for_load_state("networkidle", timeout=15_000)
                except Exception:
                    pass
                time.sleep(3)
                # Save screenshot + HTML on first page so we can inspect
                if pn == 1:
                    try:
                        Path("/home/mikeeshattuk/zr-bot/screenshots").mkdir(exist_ok=True)
                        page.screenshot(path=f"/home/mikeeshattuk/zr-bot/screenshots/{kw[:20].replace(' ','_')}_p{pn}.png", full_page=True)
                        Path(f"/home/mikeeshattuk/zr-bot/screenshots/{kw[:20].replace(' ','_')}_p{pn}.html").write_text(page.content() or "")
                    except Exception as e:
                        log.warning(f"screenshot/html save failed: {e}")
                time.sleep(random.uniform(1, 3))
                if detect_captcha(page):
                    log.warning("captcha on search — pausing 60s")
                    time.sleep(60)

                # Re-collect cards each iteration so locators are fresh.
                # Track which job_ids we've handled this page, plus DB.
                handled_ids = set()
                while True:
                    if applied_today(conn) >= config.DAILY_CAP:
                        break
                    jobs = collect_job_cards(page)
                    if not jobs:
                        log.info(f"  no jobs visible on page {pn}, moving on")
                        break
                    # Pick first unhandled & not-already-seen
                    target = None
                    for j in jobs:
                        if j[0] in handled_ids:
                            continue
                        if already_seen(conn, j[0]):
                            handled_ids.add(j[0])
                            continue
                        if is_company_blacklisted(conn, j[3]):
                            log.info(f"  skip blacklisted company: {j[3]}")
                            handled_ids.add(j[0])
                            continue
                        target = j
                        break
                    if target is None:
                        log.info(f"  page {pn} fully processed ({len(handled_ids)} jobs)")
                        break
                    job_id, card_loc, title, company = target
                    handled_ids.add(job_id)
                    # Cross-worker claim: insert a 'claimed' row atomically; if it loses the race, skip
                    _claim_err = None
                    _claimed = False
                    for _ca in range(5):
                        try:
                            conn.execute(
                                "INSERT INTO applications (job_id, url, title, company, keyword, status, applied_at, error) "
                                "VALUES (?,?,?,?,?,?,?,?)",
                                (job_id, "", title, company, kw, "claimed",
                                 datetime.utcnow().isoformat(), f"by={WORKER_TAG}"),
                            )
                            conn.commit()
                            _claimed = True
                            break
                        except sqlite3.IntegrityError:
                            # Another worker already claimed/applied — skip
                            log.info(f"  skip (claimed by another worker): {title} @ {company}")
                            break
                        except sqlite3.OperationalError as _ce:
                            _claim_err = _ce
                            if "locked" not in str(_ce).lower():
                                raise
                            time.sleep(0.5 * (2 ** _ca))
                    else:
                        # ran out of retries; log and skip this card rather than crash run()
                        log.warning(f"  claim insert failed after retries: {_claim_err}")
                        continue
                    if not _claimed:
                        continue
                    job_url = f"{ZR_BASE}/jobs-search?search={kw.replace(' ','+')}"
                    try:
                        status = attempt_apply(page, card_loc, job_id, title, company, kw, conn)
                        # Verify against ZR Applications tab (ground truth) when bot reports submitted/incomplete
                        if status in ("submitted", "incomplete"):
                            verify = verify_apply_via_applications_tab(page, title, company)
                            log.info(f"  verify result: {verify.get('status')}  ctx={verify.get('ctx','')[:100]!r}")
                            verified = verify.get("status")
                            if verified in ("submitted", "incomplete"):
                                if verified != status:
                                    log.warning(f"  STATUS-MISMATCH bot={status} -> ZR={verified}")
                                status = verified
                            elif verified == "not_in_apps":
                                # ZR doesn't show this job in Applications tab at all → bot's apply didn't register
                                log.warning(f"  NOT-IN-APPS — overriding bot's {status} -> not_recorded")
                                status = "not_recorded"
                        record(conn, job_id, job_url, title, company, kw, status)
                        log.info(f"  -> {status} :: {title} @ {company}")
                    except Exception as e:
                        log.exception(f"  failed: {e}")
                        # Recovery record can also hit a DB lock — never let it take down the worker.
                        try:
                            record(conn, job_id, job_url, title, company, kw, "error", str(e)[:200])
                        except Exception as e2:
                            log.exception(f"  failed to record error row: {e2}")
                    # Always reset back to fresh search page so cards reload
                    try:
                        page.goto(surl, wait_until="domcontentloaded", timeout=20_000)
                        page.wait_for_selector("article[id^='job-card-']", timeout=15_000)
                    except Exception:
                        pass
                    time.sleep(random.uniform(config.MIN_DELAY_S, config.MAX_DELAY_S))

        log.info(f"run finished. submitted today: {applied_today(conn)}.")
        ctx.close()


def daily_loop():
    """Run forever. After each pass, decide whether to sleep until tomorrow or retry sooner."""
    while True:
        conn = db()
        n = applied_today(conn)
        conn.close()
        if n >= config.DAILY_CAP:
            now = datetime.now(timezone.utc)
            tomorrow_local = (datetime.now() + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
            wait_s = max(60.0, (tomorrow_local - datetime.now()).total_seconds())
            log.info(f"daily cap reached ({n}/{config.DAILY_CAP}). sleeping {wait_s/3600:.1f}h until {tomorrow_local.isoformat()}")
            time.sleep(wait_s)
            continue
        try:
            run()
        except KeyboardInterrupt:
            log.info("interrupted by user")
            return
        except Exception as e:
            log.exception(f"run() crashed: {e}")
        # After a pass: short sleep, then loop
        nap = random.uniform(60, 180)    # 1-3 min between passes (target: >=1 app per 10 min)
        log.info(f"pass done. sleeping {nap/60:.0f} min before next pass.")
        time.sleep(nap)


if __name__ == "__main__":
    daily_loop()
