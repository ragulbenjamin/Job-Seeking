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

This script only READS job lists. It never applies, saves or messages anyone.
"""

import argparse
import html
import json
import os
import re
import smtplib
import sys
import time
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
SEEN_FILE = HERE / "seen_jobs.json"         # job ids already emailed, so you only get NEW ones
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


def report_blocked(page, site, notes):
    shot = HERE / f"debug_{site.lower()}.png"
    try:
        page.screenshot(path=str(shot))
    except Exception:
        pass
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


def send_email(subject, body_html):
    user = os.environ.get("GMAIL_USER")
    pwd = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
    to = os.environ.get("TO_EMAIL", user)
    if not user or not pwd:
        raise SystemExit("GMAIL_USER / GMAIL_APP_PASSWORD missing in .env")
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.attach(MIMEText(body_html, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(user, pwd)
        s.sendmail(user, [to], msg.as_string())
    log(f"Email sent to {to}")


# ---------------------------------------------------------------- main
def open_context(p, headless):
    """Real Google Chrome with the script's own saved profile (falls back to Playwright's Chromium)."""
    PROFILE_DIR.mkdir(exist_ok=True)
    opts = dict(
        user_data_dir=str(PROFILE_DIR),
        headless=headless,
        viewport={"width": 1366, "height": 900},
        args=["--disable-blink-features=AutomationControlled"],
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


def collect_jobs(notes, show):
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
        ctx.close()
    return jobs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", action="store_true", help="open a window to log in to Naukri + LinkedIn once")
    ap.add_argument("--show", action="store_true", help="show the browser window while it works")
    ap.add_argument("--days", type=int, default=3,
                    help="send jobs posted in the last N days (default 3). Jobs without a posted date are included.")
    ap.add_argument("--only-new", action="store_true", help="send only jobs not sent in an earlier email")
    ap.add_argument("--always-email", action="store_true", help="email even when there are no jobs")
    ap.add_argument("--dry-run", action="store_true", help="don't send email, save report.html")
    args = ap.parse_args()
    load_env()

    if args.login:
        login_mode()
        return

    notes = []
    jobs = collect_jobs(notes, args.show)

    seen = load_seen()
    for j in jobs:
        j["age"] = posted_age_days(j.get("posted"))
        j["is_new"] = f"{j['source']}-{j['jobId']}" not in seen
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

    if args.dry_run:
        (HERE / "report.html").write_text(body, encoding="utf-8")
        log(f"DRY RUN: {subject} -> report.html (not emailed, seen list not updated)")
        return

    if not new_jobs and not args.always_email:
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