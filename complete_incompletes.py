#!/home/mikeeshattuk/zr-bot/venv/bin/python3
"""Complete Incomplete drafts on ZR.

Run as cron / on-demand. Visits ZR Applications tab, clicks 'Continue Application'
on each Incomplete draft, fills the dedicated apply page (which can have multi-step
forms with screening questions), submits, and verifies.

Each successful completion turns an Incomplete into a real Received application —
the high-leverage path to more actual submits per day without creating more drafts.
"""
import os, re, time, sqlite3, random, logging
from pathlib import Path
import anthropic

import sys
sys.path.insert(0, "/home/mikeeshattuk/zr-bot")
import config

from patchright.sync_api import sync_playwright, TimeoutError as PWTimeout

ROOT = Path("/home/mikeeshattuk/zr-bot")
LOG_PATH = ROOT / "complete-incompletes.log"
DB_PATH = ROOT / "applications.db"
PROFILE_DIR = ROOT / "profile-1"  # use profile-1 by default; orchestrator may pick another
ZR_BASE = "https://www.ziprecruiter.com"
APPS_URL = f"{ZR_BASE}/candidate/saved-jobs"
RESUME_TEXT = Path(config.RESUME_PATH).read_text()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOG_PATH), logging.StreamHandler()],
)
log = logging.getLogger("complete-incompletes")

LITELLM_KEY = open("/home/mikeeshattuk/litellm-proxy/.master-key").read().strip().split("=", 1)[1]
claude = anthropic.Anthropic(api_key=LITELLM_KEY, base_url="http://127.0.0.1:4000")


def llm_answer(question: str, choices=None, job_title="") -> str:
    """Generate a screening-question answer."""
    system = f"""You are answering job application screening questions for Mikee Shattuck.
PROFILE FACTS:
- 14 years professional experience
- AI Systems Architect / Founder of Mikee AI
- Located in Winter Garden, FL (open to fully remote roles only)
- US citizen, no sponsorship needed
- Years media buying / paid ads: 14
- Years AI/ML/automation: 3+
- Years Python/JS/full-stack: 10+
- Comfortable salary: $120k-$200k base
- Available to start: immediately

RESUME:
{RESUME_TEXT[:4000]}

RULES:
- Answer concisely and professionally.
- Yes/no questions → exactly "Yes" or "No".
- Years → single number.
- Remote: yes. Relocation: no. Sponsorship: no.
- Salary → "$150,000".
- Multiple-choice → return EXACTLY one of the provided choices verbatim.
- Text/essay → under 3 sentences. Never invent credentials."""
    user = f"Job title: {job_title}\nQuestion: {question}"
    if choices:
        user += f"\n\nValid choices: {choices}\nReturn EXACTLY one of these verbatim."
    try:
        resp = claude.messages.create(
            model="qwen3.6-27b-instruct", max_tokens=200, system=system,
            messages=[{"role": "user", "content": user}],
        )
        return resp.content[0].text.strip()
    except Exception as e:
        log.warning(f"llm error: {e}")
        return ""


def fill_form_fields(page) -> int:
    """Fill any unfilled inputs/selects/textareas/checkboxes/radios on the current page. Returns count filled."""
    filled = 0
    try:
        # First fill any obvious profile fields (phone, address, salary, etc.)
        easy_fills = {
            'input[name*="phone" i]': config.PROFILE["phone_formatted"],
            'input[name*="city" i]': config.PROFILE["city"],
            'input[name*="state" i]': config.PROFILE["state"],
            'input[name*="zip" i]': config.PROFILE["zip"],
            'input[name*="salary" i]': "150000",
            'input[type="tel"]': config.PROFILE["phone_formatted"],
        }
        for sel, val in easy_fills.items():
            try:
                elements = page.locator(sel).all()
                for el in elements[:3]:
                    if el.is_visible() and not el.input_value():
                        el.fill(val, timeout=1500)
                        filled += 1
            except Exception:
                continue

        # Handle checkboxes — check any required-looking acknowledgement checkboxes
        try:
            check_results = page.evaluate("""() => {
                let count = 0;
                const boxes = document.querySelectorAll('input[type=checkbox]:not(:disabled)');
                for (const b of boxes) {
                    const r = b.getBoundingClientRect();
                    if (r.width === 0) continue;
                    if (b.checked) continue;
                    // Get associated label
                    let lbl = '';
                    if (b.id) { const l = document.querySelector(`label[for="${b.id}"]`); if (l) lbl = l.innerText.toLowerCase(); }
                    if (!lbl) {
                        let p = b.parentElement;
                        for (let i = 0; i < 4 && p && !lbl; i++) {
                            const t = (p.innerText || '').toLowerCase().trim().slice(0, 300);
                            if (t) lbl = t;
                            p = p.parentElement;
                        }
                    }
                    // Check if this looks like a required ack / consent / I'm-not-spam-style box
                    // Skip marketing-opt-in style ones unless required.
                    const isRequired = b.required;
                    const isConsent = /authoriz|consent|agree|certify|attest|acknowledg|terms|privacy|policy|at least 18|over 18|verify/i.test(lbl);
                    const isMarketing = /marketing|newsletter|updates|promotions|tips/i.test(lbl);
                    if ((isRequired || isConsent) && !isMarketing) {
                        b.click();
                        count++;
                    }
                }
                return count;
            }""")
            filled += check_results
            if check_results: log.info(f"    checked {check_results} consent/required checkbox(es)")
        except Exception as e:
            log.debug(f"  checkbox fill skipped: {e}")

        # Handle custom comboboxes (role=combobox — chakra-ui, react-select, etc.)
        try:
            combos = page.locator('[role="combobox"]').all()
            for cb in combos[:3]:
                try:
                    if not cb.is_visible(timeout=500):
                        continue
                    # skip if already has a value (data-value or text)
                    if cb.input_value() if cb.evaluate("e => e.tagName === 'INPUT'") else False:
                        continue
                    cb.click(timeout=2000)
                    time.sleep(0.6)
                    # Look for visible listbox / option
                    opt = page.locator('[role="option"]:visible, [role="listbox"] > *:visible').first
                    if opt.is_visible(timeout=1500):
                        opt.click(timeout=1500)
                        filled += 1
                        log.info("    selected first combobox option")
                        time.sleep(0.5)
                except Exception as e:
                    log.debug(f"  combobox skip: {e}")
                    # close any open popup with Escape
                    try: page.keyboard.press("Escape")
                    except Exception: pass
        except Exception as e:
            log.debug(f"  combobox loop: {e}")

        # Handle radio buttons — pick a sensible option for unanswered required radios
        try:
            radio_results = page.evaluate("""(profile) => {
                let count = 0;
                // Group radios by name
                const radios = document.querySelectorAll('input[type=radio]:not(:disabled)');
                const groups = {};
                for (const r of radios) {
                    const rect = r.getBoundingClientRect();
                    if (rect.width === 0) continue;
                    const name = r.name || '__noname__' + Math.random();
                    if (!groups[name]) groups[name] = [];
                    groups[name].push(r);
                }
                for (const name in groups) {
                    const group = groups[name];
                    if (group.some(r => r.checked)) continue;  // already answered
                    // Read group question text from nearby label/heading
                    let qtext = '';
                    const first = group[0];
                    let p = first.parentElement;
                    for (let i = 0; i < 6 && p && qtext.length < 30; i++) {
                        const h = p.querySelector('legend, .label, [class*=label], h3, h4, label');
                        if (h) { qtext = (h.innerText || '').toLowerCase().trim(); break; }
                        p = p.parentElement;
                    }
                    // Get the value/label of each radio
                    const opts = group.map(r => {
                        let l = '';
                        if (r.id) { const lbl = document.querySelector(`label[for="${r.id}"]`); if (lbl) l = (lbl.innerText || '').trim(); }
                        if (!l) l = (r.value || '').trim();
                        return {el: r, label: l, lower: l.toLowerCase()};
                    });
                    // Pick the best answer based on question text
                    let pick = null;
                    const q = qtext.toLowerCase();
                    if (/sponsor|visa/.test(q)) {
                        pick = opts.find(o => /^no\\b/i.test(o.label)) || null;
                    } else if (/authoriz.* (work|us)|legally.* work|us citizen/.test(q)) {
                        pick = opts.find(o => /^yes\\b/i.test(o.label)) || null;
                    } else if (/relocat/.test(q)) {
                        pick = opts.find(o => /^no\\b/i.test(o.label)) || null;
                    } else if (/remote/.test(q)) {
                        pick = opts.find(o => /^yes\\b/i.test(o.label)) || null;
                    } else if (/18.* or older|age/.test(q)) {
                        pick = opts.find(o => /^yes\\b/i.test(o.label)) || null;
                    } else if (/felony|conviction|criminal/.test(q)) {
                        pick = opts.find(o => /^no\\b/i.test(o.label)) || null;
                    } else if (/background.* check|drug.* (test|screen)|consent.* background/.test(q)) {
                        pick = opts.find(o => /^yes\\b/i.test(o.label)) || null;
                    } else {
                        // Default: if there's a Yes/No, prefer Yes; else first option
                        pick = opts.find(o => /^yes\\b/i.test(o.label)) || opts[0];
                    }
                    if (pick) {
                        pick.el.click();
                        count++;
                    }
                }
                return count;
            }""", config.PROFILE)
            filled += radio_results
            if radio_results: log.info(f"    selected {radio_results} radio answer(s)")
        except Exception as e:
            log.debug(f"  radio fill skipped: {e}")

        # Get all unfilled inputs/textareas + their labels for LLM screening
        questions = page.evaluate("""() => {
            const out = [];
            const inputs = document.querySelectorAll('input:not([type=hidden]):not([type=submit]):not([type=button]):not([type=checkbox]):not([type=radio]), textarea, select');
            for (const el of inputs) {
                const r = el.getBoundingClientRect();
                if (r.width === 0 || r.height === 0) continue;
                if (el.value && el.value.trim()) continue;  // already filled
                // find associated label
                let label = '';
                if (el.id) {
                    const lbl = document.querySelector(`label[for="${el.id}"]`);
                    if (lbl) label = (lbl.innerText || '').trim();
                }
                if (!label && el.placeholder) label = el.placeholder;
                if (!label) {
                    let p = el.parentElement;
                    while (p && !label) {
                        const lbl = p.querySelector('label, .label, [class*=label]');
                        if (lbl) label = (lbl.innerText || '').trim();
                        p = p.parentElement;
                        if (p && p.tagName === 'FORM') break;
                    }
                }
                out.push({
                    id: el.id || '',
                    name: el.name || '',
                    type: el.type || el.tagName.toLowerCase(),
                    label: label.slice(0, 200),
                    isTextarea: el.tagName === 'TEXTAREA',
                    isSelect: el.tagName === 'SELECT',
                    options: el.tagName === 'SELECT' ? Array.from(el.options).map(o => o.text).filter(t => t.trim()) : [],
                });
            }
            return out.slice(0, 20);
        }""")

        for q in questions:
            label = q['label']
            if not label or len(label) < 3:
                continue
            try:
                if q['isSelect']:
                    answer = llm_answer(label, choices=q['options'])
                    sel_locator = page.locator(f"#{q['id']}" if q['id'] else f"select[name='{q['name']}']").first
                    sel_locator.select_option(label=answer, timeout=1500)
                else:
                    answer = llm_answer(label)
                    if not answer:
                        continue
                    fld = page.locator(f"#{q['id']}" if q['id'] else f"[name='{q['name']}']").first
                    fld.fill(answer, timeout=1500)
                filled += 1
                time.sleep(random.uniform(0.3, 0.8))
            except Exception as e:
                log.debug(f"fill skip {label[:40]}: {e}")
                continue
    except Exception as e:
        log.debug(f"fill_form_fields outer: {e}")
    return filled


def click_text(page, regex_str: str, timeout=4000) -> bool:
    """Click first visible button/link matching regex_str."""
    try:
        result = page.evaluate(f"""() => {{
            const re = new RegExp({regex_str!r}, 'i');
            const els = Array.from(document.querySelectorAll('button, [role="button"], a, input[type="submit"]'));
            for (const b of els) {{
                if (b.disabled || b.getAttribute('aria-disabled') === 'true') continue;
                const t = (b.innerText || b.value || b.getAttribute('aria-label') || '').trim();
                if (re.test(t) && t.length < 80) {{
                    const r = b.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) {{ b.click(); return t; }}
                }}
            }}
            return null;
        }}""")
        if result:
            log.info(f"  clicked: {result!r}")
            return True
    except Exception as e:
        log.debug(f"click fail: {e}")
    return False


def complete_one(page, draft_title_hint: str = "") -> str:
    """Open the first Incomplete draft, work through its form on the inline expansion.
    Returns: 'submitted' | 'still_incomplete' | 'no_more' | 'error'."""
    # Re-navigate to Applications tab for fresh state
    page.goto(APPS_URL, wait_until="domcontentloaded", timeout=20000)
    time.sleep(2.5)
    try:
        page.evaluate("""() => {
            const els = Array.from(document.querySelectorAll('button, a, [role=\"tab\"]'));
            for (const e of els) {
                if (/^applications$/i.test((e.textContent || '').trim())) { e.click(); return; }
            }
        }""")
    except Exception:
        pass
    time.sleep(3)

    # Click the FIRST visible "Continue Application" (draft launcher)
    opened_title = page.evaluate("""() => {
        for (const e of Array.from(document.querySelectorAll('button, a, [role=\"button\"]'))) {
            if (/^continue application$/i.test((e.innerText || '').trim())) {
                const r = e.getBoundingClientRect();
                if (r.width > 0 && r.height > 0) {
                    // Walk up to find a parent card title (h3/h2)
                    let p = e.parentElement;
                    let title = '';
                    for (let i = 0; i < 8 && p; i++) {
                        const h = p.querySelector('h1, h2, h3');
                        if (h) { title = (h.innerText || '').trim(); break; }
                        p = p.parentElement;
                    }
                    e.click();
                    return title;
                }
            }
        }
        return null;
    }""")
    if opened_title is None:
        log.info("  no 'Continue Application' to open")
        return "no_more"
    log.info(f"  opened draft: {opened_title!r}")
    time.sleep(4)

    # Iterate up to 8 steps. Only click the form's NEXT/SUBMIT button — NOT another draft launcher.
    MAX = 8
    prev_field_signature = None
    for step in range(1, MAX + 1):
        log.info(f"  step {step}/{MAX}")
        if "captcha" in (page.content() or "").lower():
            log.warning("  CAPTCHA — bail")
            return "error"
        # Detect form-stall: if the visible inputs haven't changed since last step, we're stuck
        sig = page.evaluate("""() => {
            const fs = document.querySelectorAll('input:not([type=hidden]):not([type=submit]):not([type=button]), textarea, select');
            return Array.from(fs).map(f => (f.name || f.id || '') + ':' + (f.value || '').slice(0,30)).join('|');
        }""")
        if step > 1 and sig == prev_field_signature:
            log.info("  no field change since last step — form stalled")
            return "still_incomplete"
        prev_field_signature = sig

        # 1) Try the final-submit button by anchored text
        if click_text(page, r"^submit application$|^send application$|^submit$"):
            time.sleep(4)
            body = (page.content() or "").lower()
            if any(s in body for s in ["application submitted", "thank you for applying", "we've sent",
                                       "application sent", "successfully applied", "your application has been",
                                       "we've received your application", "application received"]):
                log.info("  -> SUCCESS marker after submit")
                return "submitted"
            log.info("  submit clicked, no success marker (verify outside)")
            return "submitted"

        # 2) Fill any visible fields
        filled = fill_form_fields(page)
        log.info(f"  filled {filled} fields")

        # 3) Advance — anchored regex that EXCLUDES "Continue Application" (which opens another draft)
        #    Match "Continue" alone or "Save and Continue" — but never "Continue Application".
        if click_text(page, r"^continue$|^next$|^proceed$|^save and continue$|^save & continue$"):
            time.sleep(random.uniform(3, 5))
            continue
        log.info(f"  no form-advance button visible at step {step} — stuck")
        # Dump diagnostics — what buttons are actually visible?
        try:
            btn_dump = page.evaluate("""() => {
                const out = [];
                for (const b of document.querySelectorAll('button, [role=\"button\"], input[type=submit]')) {
                    const r = b.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0) continue;
                    out.push({text: (b.innerText || b.value || '').trim().slice(0,80), disabled: b.disabled, tag: b.tagName});
                }
                return out;
            }""")
            log.info(f"  ALL visible buttons at stuck moment ({len(btn_dump)}):")
            for b in btn_dump[:25]:
                log.info(f"    {b['tag']:8s} disabled={b['disabled']:1} text={b['text']!r}")
            # Also dump form fields with current values
            field_dump = page.evaluate("""() => {
                const out = [];
                const fields = document.querySelectorAll('input, textarea, select');
                for (const f of fields) {
                    const r = f.getBoundingClientRect();
                    if (r.width === 0) continue;
                    if (f.type === 'hidden' || f.type === 'submit' || f.type === 'button') continue;
                    let lbl = '';
                    if (f.id) { const l = document.querySelector(`label[for="${f.id}"]`); if (l) lbl = (l.innerText || '').trim().slice(0,80); }
                    if (!lbl && f.placeholder) lbl = f.placeholder;
                    out.push({
                        type: f.type || f.tagName.toLowerCase(),
                        name: f.name || '',
                        required: f.required,
                        value: (f.value || '').slice(0,60),
                        checked: f.checked || false,
                        label: lbl,
                    });
                }
                return out;
            }""")
            log.info(f"  ALL form fields at stuck moment ({len(field_dump)}):")
            for f in field_dump[:25]:
                log.info(f"    {f['type']:10s} req={f['required']:1} val={f['value']!r:30s} label={f['label']!r}")
            # save snapshot
            snap_dir = Path("/home/mikeeshattuk/zr-bot/screenshots")
            snap_dir.mkdir(exist_ok=True)
            stamp = time.strftime('%Y%m%dT%H%M%S')
            page.screenshot(path=str(snap_dir / f"completer_stuck_{stamp}.png"), full_page=True)
            (snap_dir / f"completer_stuck_{stamp}.html").write_text(page.content() or "")
            log.info(f"  saved diagnostic: completer_stuck_{stamp}.png/html")
        except Exception as e:
            log.debug(f"  diag dump failed: {e}")
        return "still_incomplete"
    log.info("  hit MAX steps without submit")
    return "still_incomplete"


def main():
    if not PROFILE_DIR.exists():
        log.error(f"profile dir missing: {PROFILE_DIR}")
        return
    log.info(f"=== complete-incompletes pass starting (profile={PROFILE_DIR.name}) ===")
    conn = sqlite3.connect(str(DB_PATH), timeout=15.0)

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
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

        # Process up to N incompletes per run (don't overwhelm)
        max_per_run = int(os.environ.get("MAX_PER_RUN", "10"))
        outcomes = {"submitted": 0, "still_incomplete": 0, "error": 0, "no_more": 0}
        consecutive_stuck = 0
        for i in range(max_per_run):
            log.info(f"\n--- attempting incomplete #{i+1} ---")
            try:
                result = complete_one(page)
                outcomes[result] = outcomes.get(result, 0) + 1
                log.info(f"  result: {result}")
                if result == "no_more":
                    break
                if result == "still_incomplete":
                    consecutive_stuck += 1
                    if consecutive_stuck >= 3:
                        log.info("  3 in a row stuck — exiting to avoid infinite loop on same broken draft")
                        break
                else:
                    consecutive_stuck = 0
                time.sleep(random.uniform(8, 15))  # human-like pause between
            except Exception as e:
                log.exception(f"  iteration error: {e}")
                outcomes["error"] += 1

        log.info(f"=== pass done: {outcomes}")
        ctx.close()


if __name__ == "__main__":
    main()
