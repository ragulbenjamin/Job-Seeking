"""
Job Radar (local) - collects new recommended jobs from Naukri and LinkedIn
and emails them to you. Runs fully on your own computer.

Uses its OWN Chrome profile (folder radar_profile/ next to this script), so it stays logged in.
FIRST TIME:   python job_radar.py --login      (a Chrome window opens - log in to Naukri AND LinkedIn,
                                                then come back here and press Enter. Needed only once,
                                                or again when a site logs you out.)
EVERY DAY:    python job_radar.py --show       (emails jobs posted in the last 3 days, newest first;
                                                --days 7 for a week, --only-new to skip ones already sent)
TEST:         python job_radar.py --dry-run --show   (saves report.html, no email, shows the window)

Settings come from a file named .env next to this script:
    GMAIL_USER=ragulbenjamin410@gmail.com
    GMAIL_APP_PASSWORD=xxxxxxxxxxxxxxxx
    TO_EMAIL=ragulbenjamin410@gmail.com

Optional in .env (used when you answer "yes" to apply):
    MATCH_KEYWORDS=python,django,backend     only apply when the job title has one of these words
                                             (empty = every job recommended for your profile)
    SKIP_KEYWORDS=intern,sales               never apply when the title has one of these words

APPLY:        at the start it asks  "Apply to jobs that match your profile? (yes/no)"
                yes -> applies (Naukri "Apply", LinkedIn "Easy Apply" only) and emails the applied list
                no  -> only emails the job list, applies to nothing
              --apply yes / --apply no answers it without asking (for scheduled runs);
              --max-apply N  caps applications per run (default 10).
Jobs that need extra questions answered, or apply on the company's own site, are NOT applied -
they are listed in the email as "Apply yourself".
"""

import argparse
import html
import json
import os
import re
import shutil
import smtplib
import subprocess
import sys
import time
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
SEEN_FILE = HERE / "seen_jobs.json"         # job ids already emailed, so you only get NEW ones
APPLIED_FILE = HERE / "applied_jobs.json"   # jobs this script applied to, so it never applies twice
LOG_FILE = HERE / "job_radar.log"
PROFILE_DIR = HERE / "radar_profile"         # the script's own Chrome profile (keeps the logins)

NAUKRI_URL = "https://www.naukri.com/mnjuser/recommendedjobs"
LINKEDIN_URL = "https://www.linkedin.com/jobs/collections/recommended/"
LINKEDIN_JOBS_HOME = "https://www.linkedin.com/jobs/"        # 'Top job picks for you' etc.


# ---------------------------------------------------------------- helpers
def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_env():
    env_path = HERE / ".env"
    if env_path.exists():
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if raw and not raw.startswith("#") and "=" in raw:
                k, v = raw.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def load_seen():
    if SEEN_FILE.exists():
        return set(json.loads(SEEN_FILE.read_text(encoding="utf-8")))
    return set()


def save_seen(seen):
    SEEN_FILE.write_text(json.dumps(sorted(seen), indent=0), encoding="utf-8")


def load_applied():
    if APPLIED_FILE.exists():
        return json.loads(APPLIED_FILE.read_text(encoding="utf-8"))
    return {}


def save_applied(applied):
    APPLIED_FILE.write_text(json.dumps(applied, indent=1, ensure_ascii=False), encoding="utf-8")


def report_blocked(page, site, notes):
    shot = HERE / f"debug_{site.lower()}.png"
    try:
        page.screenshot(path=str(shot))
    except Exception:
        pass
    try:
        denied = "access denied" in page.inner_text("body", timeout=3000).lower()[:600]
    except Exception:
        denied = False
    if denied:
        log(f"{site}: ACCESS DENIED by the site's firewall (not a login problem). Page was: {page.url}  "
            f"(screenshot: {shot.name})")
        notes.append(f"{site} returned 'Access Denied' (its firewall blocked this run, the login is fine) - "
                     f"see {shot.name}. Try again later, or run:  python job_radar.py --show")
        return
    log(f"{site}: NOT LOGGED IN / blocked. Page was: {page.url}  (screenshot: {shot.name})")
    notes.append(f"{site} is logged out or blocked the automated browser - see {shot.name}. "
                 f"If it is a login page run:  python job_radar.py --login")


def is_login_or_captcha(page):
    url = page.url.lower()
    if any(k in url for k in ("login", "signin", "checkpoint", "authwall", "challenge")):
        return True
    try:
        txt = page.inner_text("body", timeout=3000).lower()
    except Exception:
        return False
    head = txt[:600]
    if "access denied" in head or "captcha" in txt[:3000] or "verify you are human" in txt[:3000]:
        return True
    if "linkedin.com" in url and "join now" in head and "sign in" in head:      # LinkedIn logged-out guest page
        return True
    if "naukri.com" in url and "register" in head and "login" in head:          # Naukri logged-out header
        return True
    return False


def lpa(text):
    """Convert LinkedIn '2.5M INR/yr - 4M INR/yr' or '₹500K/yr' to lakhs."""
    def conv(m):
        num, unit = float(m.group(1)), m.group(2).upper()
        val = num * (10 if unit == "M" else 0.01)   # 1M = 10 L, 1K = 0.01 L
        return f"₹{val:g}L"
    return re.sub(r"(?:₹|INR\s*)?([\d.]+)\s*([MK])(?:\s*INR)?", conv, text)


# ---------------------------------------------------------------- Naukri
NAUKRI_JS = r"""
() => {
  const q = (el, s) => el.querySelector(s);
  const t = (el) => el ? el.innerText.trim() : "";
  return [...document.querySelectorAll('article[data-job-id]')].map(a => {
    const link = q(a, 'a.title, a[class*="title"]');
    const spans = [...a.querySelectorAll('span.ellipsis')].map(s => s.innerText.trim());
    const posted = [...a.querySelectorAll('span.fw500')].map(s => s.innerText.trim()).pop() || "";
    return {
      jobId: a.getAttribute('data-job-id'),
      title: t(link),
      url: link ? link.href.split('?')[0] : "",
      company: t(q(a, '.subTitle, [class*="comp-name"]')),
      experience: spans[0] || "",
      salary: spans[1] || "",
      location: spans[2] || "",
      posted: posted,
    };
  });
}
"""


def get_naukri(page, notes):
    log("Naukri: opening recommended jobs")
    page.goto(NAUKRI_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(5000)
    if is_login_or_captcha(page):
        report_blocked(page, "Naukri", notes)
        return []
    if "recommendedjobs" not in page.url:            # sometimes bounces to the homepage right after login
        log(f"Naukri: redirected to {page.url} - opening recommended jobs again")
        page.goto(NAUKRI_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(6000)
    # click the "Profile (N)" tab if it exists
    try:
        page.get_by_text(re.compile(r"^\s*Profile\s*\(\d+\)")).first.click(timeout=8000)
        page.wait_for_timeout(3000)
    except Exception:
        log("Naukri: 'Profile (N)' tab not found, using default list")
    # scroll to load all cards
    last = -1
    for _ in range(25):
        page.mouse.wheel(0, 4000)
        page.wait_for_timeout(1200)
        n = page.locator("article[data-job-id]").count()
        if n == last:
            break
        last = n
    jobs = page.evaluate(NAUKRI_JS)
    if not jobs:
        page.screenshot(path=str(HERE / "debug_naukri.png"))
        log(f"Naukri: no job cards on {page.url} - see debug_naukri.png")
        notes.append("Naukri page loaded but no jobs were read - check debug_naukri.png.")
    for j in jobs:
        j["source"] = "Naukri"
        if not j["salary"] or "not disclosed" in j["salary"].lower():
            j["salary"] = "Not disclosed"
    log(f"Naukri: found {len(jobs)} jobs")
    return jobs


# ---------------------------------------------------------------- LinkedIn
LINKEDIN_JS = r"""
() => {
  const clean = (x) => (x || "").replace(/\s+/g, ' ').trim();
  const idOf = (el) => {
    const a = el.getAttribute('data-occludable-job-id') || el.getAttribute('data-job-id');
    if (a && /^\d+$/.test(a)) return a;
    const link = el.querySelector('a[href*="/jobs/view/"], a[href*="currentJobId="]');
    if (!link) return null;
    const m = link.href.match(/\/jobs\/view\/(\d+)/) || link.href.match(/currentJobId=(\d+)/);
    return m ? m[1] : null;
  };
  // candidate cards: old/new list items + any element wrapping a job link
  const cards = new Set([...document.querySelectorAll('li[data-occludable-job-id], [data-job-id]')]);
  document.querySelectorAll('a[href*="/jobs/view/"], a[href*="currentJobId="]').forEach(a => {
    const c = a.closest('li') || a.closest('[data-job-id]') || a.parentElement;
    if (c) cards.add(c);
  });
  const skip = /^(promoted|easy apply|actively reviewing|viewed|applied|saved|be an early applicant|\d+ (applicants?|connections?|school alumni|company alumni).*|.*works? here|dismiss.*|new)$/i;
  const out = [];
  cards.forEach(card => {
    const id = idOf(card);
    if (!id) return;
    const titleEl = card.querySelector('a.job-card-list__title--link strong, a.job-card-container__link strong, a[href*="/jobs/view/"] strong')
                 || card.querySelector('a.job-card-list__title--link, a.job-card-container__link, a[href*="/jobs/view/"]');
    let title = titleEl ? clean(titleEl.getAttribute('aria-label') || titleEl.innerText).split(' with verification')[0] : "";
    const lines = (card.innerText || "").split('\n').map(clean).filter(l => l && !skip.test(l));
    // dedupe consecutive repeats (LinkedIn repeats the title for screen readers)
    const uniq = lines.filter((l, i) => l !== lines[i - 1]);
    const norm = (x) => clean(x).replace(/\s*\(verified job\)\s*/ig, ' ').replace(/\s+with verification$/i, '').trim().toLowerCase();
    if (!title) title = uniq[0] || "";
    title = clean(title.replace(/\s*\(verified job\)\s*/ig, ' ').replace(/\s+with verification$/i, ''));
    const nt = norm(title);
    // drop the title (LinkedIn repeats it, sometimes with "(Verified job)") so the next line is the company
    const rest = uniq.filter(l => { const n = norm(l); return n && n !== nt && !n.startsWith(nt) && !nt.startsWith(n); });
    let company = clean((card.querySelector('.artdeco-entity-lockup__subtitle, .job-card-container__primary-description') || {}).innerText);
    if (!company || norm(company) === nt) company = rest[0] || "";
    const location = clean((card.querySelector('.artdeco-entity-lockup__caption, .job-card-container__metadata-wrapper li') || {}).innerText)
                  || rest.find(l => l !== company && /(india|remote|hybrid|on-site|bengaluru|bangalore|chennai|hyderabad|pune|mumbai|delhi|noida|gurugram|,)/i.test(l)) || "";
    const salary = rest.find(l => /(₹|inr|\d+(\.\d+)?\s*[kml]\b.*\/yr|lpa)/i.test(l)) || "";
    const timeEl = card.querySelector('time');
    const posted = clean(timeEl ? timeEl.innerText : (rest.find(l => /\b(ago|hour|day|week|month)s?\b/i.test(l)) || ""));
    out.push({ jobId: id, title, company, location, salary, posted });
  });
  return out;
}
"""

LINKEDIN_SCROLL_JS = r"""
() => {
  const li = document.querySelector('li[data-occludable-job-id], a[href*="/jobs/view/"], a[href*="currentJobId="]');
  let el = li ? li.parentElement : null;
  while (el && el !== document.body) {
    const s = getComputedStyle(el);
    if ((s.overflowY === 'auto' || s.overflowY === 'scroll') && el.scrollHeight > el.clientHeight) {
      el.scrollTop = el.scrollTop + 800;
      return el.scrollTop;
    }
    el = el.parentElement;
  }
  window.scrollBy(0, 800);
  return window.scrollY;
}
"""


def get_linkedin(page, notes):
    jobs = []
    # the 'recommended' collection is sometimes empty ("No matching jobs found") - then use the Jobs home picks
    for url in (LINKEDIN_URL, LINKEDIN_JOBS_HOME):
        log(f"LinkedIn: opening {url}")
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(6000)
        if is_login_or_captcha(page):
            report_blocked(page, "LinkedIn", notes)
            return []
        # scroll the job list slowly so every card renders its text
        for _ in range(12):
            page.evaluate(LINKEDIN_SCROLL_JS)
            page.wait_for_timeout(900)
        jobs = page.evaluate(LINKEDIN_JS)
        if jobs:
            break
        log(f"LinkedIn: no jobs on {url}")
    if not jobs:
        page.screenshot(path=str(HERE / "debug_linkedin.png"))
        log("LinkedIn: logged in but no job cards found (page layout changed?) - see debug_linkedin.png")
        notes.append("LinkedIn page loaded but no jobs were read - check debug_linkedin.png.")
    best = {}
    for j in jobs:                                   # same job can appear twice; keep the one with most text
        cur = best.get(j["jobId"])
        if cur is None or len("".join(map(str, j.values()))) > len("".join(map(str, cur.values()))):
            best[j["jobId"]] = j
    out = []
    for j in best.values():
        j["source"] = "LinkedIn"
        j["url"] = f"https://www.linkedin.com/jobs/view/{j['jobId']}/"
        j["experience"] = ""
        sal = j.get("salary") or ""
        j["salary"] = lpa(sal) if re.search(r"\d", sal) else "Not disclosed"
        out.append(j)
    log(f"LinkedIn: found {len(out)} jobs")
    return out


def posted_age_days(posted):
    """'Just now' / 'Today' / '5 hours ago' -> 0, 'Yesterday' -> 1, '3 days ago' -> 3, '30+ days ago' -> 30,
    '2 weeks ago' -> 14, '1 month ago' -> 30. Unknown -> None."""
    t = (posted or "").lower()
    if not t:
        return None
    if any(k in t for k in ("just now", "today", "few hours", "minute", "hour", "moment")):
        return 0
    if "yesterday" in t:
        return 1
    m = re.search(r"(\d+)\+?\s*(d|day|days|w|week|weeks|mo|month|months)\b", t)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    if unit.startswith("w"):
        return n * 7
    if unit.startswith("mo") or unit.startswith("month"):
        return n * 30
    return n


# ---------------------------------------------------------------- apply
def keywords(name):
    return [k.strip().lower() for k in os.environ.get(name, "").split(",") if k.strip()]


def matches_profile(job):
    """Every job here is already 'recommended for your profile'; MATCH/SKIP_KEYWORDS narrow it further."""
    title = (job.get("title") or "").lower()
    if any(k in title for k in keywords("SKIP_KEYWORDS")):
        return False
    want = keywords("MATCH_KEYWORDS")
    return not want or any(k in title for k in want)


def body_text(page):
    try:
        return page.inner_text("body", timeout=5000).lower()
    except Exception:
        return ""


def apply_naukri(page, job):
    """Returns (status, reason). status: applied / skipped."""
    page.goto(job["url"], wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(4000)
    if is_login_or_captcha(page):
        return "skipped", "Naukri blocked / logged out"
    if page.get_by_role("button", name=re.compile(r"company site", re.I)).count():
        return "skipped", "applies on company site"
    if page.get_by_role("button", name=re.compile(r"^\s*applied\s*$", re.I)).count():
        return "applied", "already applied earlier"
    btn = page.get_by_role("button", name=re.compile(r"^\s*apply\s*$", re.I))
    if not btn.count():
        return "skipped", "no Apply button"
    btn.first.click(timeout=10000)
    page.wait_for_timeout(5000)
    # Naukri asks recruiter questions in a chat drawer - the application is NOT sent until answered
    if page.locator("[class*='chatbot_Drawer'], [class*='chatbot_DrawerContentWrapper']").count():
        return "skipped", "needs recruiter questions answered"
    txt = body_text(page)
    if ("successfully applied" in txt or "applied to" in txt
            or page.get_by_role("button", name=re.compile(r"^\s*applied\s*$", re.I)).count()):
        return "applied", ""
    return "skipped", "Apply clicked but no confirmation - check on Naukri"


def linkedin_discard(page):
    for name in (r"^dismiss$", r"^discard$"):
        try:
            page.get_by_role("button", name=re.compile(name, re.I)).first.click(timeout=3000)
            page.wait_for_timeout(1000)
        except Exception:
            pass


def apply_linkedin(page, job):
    """Easy Apply only, and only when every step is already filled in (LinkedIn remembers your answers)."""
    page.goto(job["url"], wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(5000)
    if is_login_or_captcha(page):
        return "skipped", "LinkedIn blocked / logged out"
    btn = page.locator("button.jobs-apply-button, button[aria-label*='Easy Apply']").filter(
        has_text=re.compile(r"easy apply", re.I))
    if not btn.count():
        if re.search(r"\bapplied\b.{0,20}\bago\b", body_text(page)[:4000]):
            return "applied", "already applied earlier"
        return "skipped", "not Easy Apply (company site)"
    btn.first.click(timeout=10000)
    page.wait_for_timeout(2500)
    dialog = page.locator("[role='dialog']").first
    for _ in range(10):
        submit = dialog.get_by_role("button", name=re.compile(r"submit application", re.I))
        if submit.count():
            submit.first.click(timeout=10000)
            page.wait_for_timeout(4000)
            try:   # close the "Your application was sent" box
                page.get_by_role("button", name=re.compile(r"^(done|dismiss)$", re.I)).first.click(timeout=3000)
            except Exception:
                pass
            return "applied", ""
        step = dialog.get_by_role("button", name=re.compile(r"^(next|review|continue to next step|review your application)$", re.I))
        if not step.count():
            linkedin_discard(page)
            return "skipped", "Easy Apply form not understood"
        step.first.click(timeout=10000)
        page.wait_for_timeout(1500)
        if dialog.locator(".artdeco-inline-feedback--error, [data-test-form-element-error-messages]").count():
            linkedin_discard(page)
            return "skipped", "needs questions answered"
    linkedin_discard(page)
    return "skipped", "Easy Apply has too many steps"


def apply_jobs(page, jobs, applied_store, max_apply):
    """Apply to `jobs` in order until max_apply new applications. Returns (applied, skipped) lists."""
    done, skipped = [], []
    for j in jobs:
        if len(done) >= max_apply:
            break
        fn = apply_naukri if j["source"] == "Naukri" else apply_linkedin
        try:
            status, reason = fn(page, j)
        except Exception as e:
            status, reason = "skipped", f"error: {e.__class__.__name__}"
        j["apply_reason"] = reason
        log(f"Apply {j['source']}: {status} - {j.get('title')} @ {j.get('company')} {('(' + reason + ')') if reason else ''}")
        if status == "applied":
            applied_store[f"{j['source']}-{j['jobId']}"] = {
                "title": j.get("title"), "company": j.get("company"), "url": j.get("url"),
                "date": datetime.now().strftime("%Y-%m-%d %H:%M"), "note": reason}
            save_applied(applied_store)
            if reason != "already applied earlier":
                done.append(j)
        else:
            skipped.append(j)
        page.wait_for_timeout(3000)              # go slowly, like a person
    return done, skipped


# ---------------------------------------------------------------- email
def build_html(new_jobs, notes, today, days=None):
    def rows(jobs, prefix):
        # newest first (unknown posting date last), then disclosed salary first
        jobs = sorted(jobs, key=lambda j: (j.get("age") is None, j.get("age") or 0, j["salary"] == "Not disclosed"))
        out = []
        for i, j in enumerate(jobs, 1):
            e = {k: html.escape(str(j.get(k, "") or "")) for k in
                 ("title", "url", "company", "experience", "salary", "location", "posted")}
            badge = " <b style='color:#fff;background:#0a7d32;padding:1px 5px;border-radius:3px'>NEW</b>" if j.get("is_new") else ""
            out.append(
                f"<tr><td>{prefix}{i}</td><td><a href='{e['url']}'>{e['title'] or 'Job'}</a>{badge}</td>"
                f"<td>{e['company']}</td><td>{e['experience']}</td><td>{e['salary']}</td>"
                f"<td>{e['location']}</td><td>{e['posted']}</td></tr>")
        return "".join(out)

    head = ("<tr style='background:#eee'><th>Code</th><th>Title</th><th>Company</th>"
            "<th>Exp</th><th>Package</th><th>Location</th><th>Posted</th></tr>")
    style = "border-collapse:collapse;font-family:Arial;font-size:13px"
    parts = [f"<h2>Job Radar – {today}</h2>"]
    if days:
        parts.append(f"<p>Jobs posted in the last {days} day(s), newest first. <b>NEW</b> = not in an earlier email.</p>")
    for n in notes:
        parts.append(f"<p style='color:#b00'><b>Note:</b> {html.escape(n)}</p>")
    for src, prefix in (("Naukri", "N"), ("LinkedIn", "L")):
        jobs = [j for j in new_jobs if j["source"] == src]
        n_new = sum(1 for j in jobs if j.get("is_new"))
        parts.append(f"<h3>{src} ({len(jobs)} jobs, {n_new} new)</h3>")
        if jobs:
            parts.append(f"<table border='1' cellpadding='5' style='{style}'>{head}{rows(jobs, prefix)}</table>")
        else:
            parts.append(f"<p>No jobs posted in the last {days} days.</p>" if days else "<p>No jobs.</p>")
    return "".join(parts)


def build_apply_html(applied, skipped, max_apply):
    style = "border-collapse:collapse;font-family:Arial;font-size:13px"

    def table(jobs, with_reason):
        head = ("<tr style='background:#eee'><th>#</th><th>Source</th><th>Title</th><th>Company</th>"
                "<th>Location</th>" + ("<th>Why not applied</th>" if with_reason else "") + "</tr>")
        rows = []
        for i, j in enumerate(jobs, 1):
            e = {k: html.escape(str(j.get(k, "") or "")) for k in
                 ("source", "title", "url", "company", "location", "apply_reason")}
            rows.append(f"<tr><td>{i}</td><td>{e['source']}</td><td><a href='{e['url']}'>{e['title'] or 'Job'}</a></td>"
                        f"<td>{e['company']}</td><td>{e['location']}</td>"
                        + (f"<td>{e['apply_reason']}</td>" if with_reason else "") + "</tr>")
        return f"<table border='1' cellpadding='5' style='{style}'>{head}{''.join(rows)}</table>"

    parts = [f"<h2 style='color:#0a7d32'>Applied jobs ({len(applied)})</h2>"]
    parts.append(table(applied, False) if applied else "<p>No new applications were sent this run.</p>")
    if len(applied) >= max_apply:
        parts.append(f"<p>Stopped at the limit of {max_apply} applications for this run.</p>")
    if skipped:
        parts.append(f"<h3>Apply yourself ({len(skipped)}) - matched your profile but could not be applied automatically</h3>")
        parts.append(table(skipped, True))
    parts.append("<hr>")
    return "".join(parts)


def send_email(subject, body_html):
    user = os.environ.get("GMAIL_USER")
    pwd = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
    to = os.environ.get("TO_EMAIL", user)
    if not user or not pwd:
        raise SystemExit("GMAIL_USER / GMAIL_APP_PASSWORD missing in .env")
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.attach(MIMEText(body_html, "html", "utf-8"))
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
            try:
                s.login(user, pwd)
            except smtplib.SMTPServerDisconnected as e:   # Gmail sometimes just hangs up on a bad password
                raise smtplib.SMTPAuthenticationError(535, str(e)) from e
            s.sendmail(user, [to], msg.as_string())
    except smtplib.SMTPAuthenticationError:
        warn = ("Gmail App Password is expired or wrong - the job email was NOT sent. "
                "Make a new one at https://myaccount.google.com/apppasswords and put it in "
                f"GMAIL_APP_PASSWORD in {HERE / '.env'}")
        log("PASSWORD PROBLEM: " + warn)
        if shutil.which("notify-send"):            # desktop pop-up so a scheduled run is noticed too
            subprocess.run(["notify-send", "-u", "critical", "Job Radar: Gmail password expired", warn],
                           check=False)
        raise SystemExit("\n*** " + warn + " ***\n")
    log(f"Email sent to {to}")


# ---------------------------------------------------------------- main
def open_context(p, headless):
    """Real Google Chrome with the script's own saved profile (falls back to Playwright's Chromium)."""
    PROFILE_DIR.mkdir(exist_ok=True)
    # Naukri's firewall (Akamai) blocks headless Chrome ("Access Denied"), so a run without --show
    # still starts a normal Chrome, just placed off-screen where you don't see it.
    args = ["--disable-blink-features=AutomationControlled"]
    if headless:
        args += ["--window-position=-32000,-32000", "--start-minimized"]
    opts = dict(
        user_data_dir=str(PROFILE_DIR),
        headless=False,
        viewport={"width": 1366, "height": 900},
        args=args,
        ignore_default_args=["--enable-automation"],
    )
    try:
        return p.chromium.launch_persistent_context(channel="chrome", **opts)
    except Exception as e:
        log(f"Google Chrome not usable ({e.__class__.__name__}), using Playwright Chromium")
        return p.chromium.launch_persistent_context(**opts)


def login_mode():
    """Open a visible window so you can log in to both sites once; the login is saved in radar_profile/."""
    with sync_playwright() as p:
        ctx = open_context(p, headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.naukri.com/nlogin/login", wait_until="domcontentloaded")
        page2 = ctx.new_page()
        page2.goto("https://www.linkedin.com/login", wait_until="domcontentloaded")
        print("\nA Chrome window opened with two tabs: Naukri and LinkedIn.")
        print("Log in to BOTH (tick 'Remember me' / 'Keep me signed in' if shown).")
        input("When both show your logged-in home page, press Enter here to save and close... ")
        for name, url in (("Naukri", "https://www.naukri.com/mnjuser/homepage"), ("LinkedIn", LINKEDIN_JOBS_HOME)):
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(7000)                 # let login redirects finish before checking
            print(f"  {name}: {'NOT logged in' if is_login_or_captcha(page) else 'logged in OK'}")
        ctx.close()
    log("Login mode finished - session saved in radar_profile/")


def collect_jobs(notes, show, after=None):
    """after(page, jobs) runs in the same logged-in browser before it closes (used for applying)."""
    jobs = []
    with sync_playwright() as p:
        ctx = open_context(p, headless=not show)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        for fn in (get_naukri, get_linkedin):
            try:
                jobs += fn(page, notes)
            except Exception as e:
                notes.append(f"{fn.__name__.replace('get_', '').title()} failed: {e}")
                log(f"ERROR {fn.__name__}: {e}")
        if after:
            try:
                after(page, jobs)
            except Exception as e:
                notes.append(f"Applying stopped with an error: {e}")
                log(f"ERROR apply: {e}")
        ctx.close()
    return jobs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", action="store_true", help="open a window to log in to Naukri + LinkedIn once")
    ap.add_argument("--show", action="store_true", help="show the browser window while it works")
    ap.add_argument("--days", type=int, default=3,
                    help="send jobs posted in the last N days (default 3). Jobs without a posted date are included.")
    ap.add_argument("--only-new", action="store_true", help="send only jobs not sent in an earlier email")
    ap.add_argument("--always-email", action="store_true", default=True,
                    help="email even when there are no jobs (now the default)")
    ap.add_argument("--skip-empty-email", dest="always_email", action="store_false",
                    help="don't email when there are no jobs")
    ap.add_argument("--dry-run", action="store_true", help="don't send email, save report.html")
    ap.add_argument("--apply", choices=["yes", "no"], help="answer the 'apply?' question without asking")
    ap.add_argument("--max-apply", type=int, default=10, help="most applications to send in one run (default 10)")
    args = ap.parse_args()
    load_env()

    if args.login:
        login_mode()
        return

    answer = args.apply
    if answer is None:
        if sys.stdin.isatty():
            while answer not in ("yes", "no"):
                reply = input("Apply to jobs that match your profile? (yes/no): ").strip().lower()
                answer = {"y": "yes", "n": "no"}.get(reply, reply)
        else:
            answer = "no"                          # scheduled run with no --apply: never apply
    do_apply = answer == "yes" and not args.dry_run
    if answer == "yes" and args.dry_run:
        log("DRY RUN: not applying to anything")
    log(f"Apply to matched jobs: {'YES (max ' + str(args.max_apply) + ')' if do_apply else 'NO - email only'}")

    seen = load_seen()
    applied_store = load_applied()
    applied, skipped = [], []

    def mark(jobs):
        for j in jobs:
            j["age"] = posted_age_days(j.get("posted"))
            j["is_new"] = f"{j['source']}-{j['jobId']}" not in seen

    def apply_step(page, jobs):
        mark(jobs)
        targets = [j for j in jobs
                   if (j["age"] is None or j["age"] <= args.days)
                   and f"{j['source']}-{j['jobId']}" not in applied_store
                   and matches_profile(j)]
        targets.sort(key=lambda j: (j["age"] is None, j["age"] or 0))
        log(f"Applying: {len(targets)} matched jobs not applied before (max {args.max_apply} this run)")
        a, sk = apply_jobs(page, targets, applied_store, args.max_apply)
        applied.extend(a)
        skipped.extend(sk)

    notes = []
    jobs = collect_jobs(notes, args.show, apply_step if do_apply else None)
    mark(jobs)
    # recently added = posted within --days (jobs with no posted date are kept so nothing is lost)
    new_jobs = [j for j in jobs if j["age"] is None or j["age"] <= args.days]
    if args.only_new:
        new_jobs = [j for j in new_jobs if j["is_new"]]
    log(f"Selected {len(new_jobs)} of {len(jobs)} jobs posted in the last {args.days} day(s)"
        f"{' (only new)' if args.only_new else ''}")
    nk = sum(j["source"] == "Naukri" for j in new_jobs)
    li = len(new_jobs) - nk
    n_new = sum(1 for j in new_jobs if j["is_new"])
    today = datetime.now().strftime("%d %b %Y")
    subject = (f"Job Radar – {today}: {len(new_jobs)} jobs from last {args.days} days, {n_new} new "
               f"(Naukri {nk}, LinkedIn {li})")
    body = build_html(new_jobs, notes, today, args.days)
    if do_apply:
        subject = f"Applied {len(applied)} jobs | " + subject
        body = build_apply_html(applied, skipped, args.max_apply) + body

    if args.dry_run:
        (HERE / "report.html").write_text(body, encoding="utf-8")
        log(f"DRY RUN: {subject} -> report.html (not emailed, seen list not updated)")
        return

    if not new_jobs and not applied and not args.always_email:
        for n in notes:
            log(f"NOTE: {n}")
        log(f"No jobs to send - email not sent ({subject})")
        return

    send_email(subject, body)
    seen.update(f"{j['source']}-{j['jobId']}" for j in jobs)
    save_seen(seen)
    log(f"Done: {subject}")


if __name__ == "__main__":
    main()


    # python job_radar.py --login
    #  run commands 
    # python job_radar.py --dry-run --apply no           ----------------->   only check jobs
    # python job_radar.py  ------------> mail send to your email