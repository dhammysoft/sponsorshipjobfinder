#!/usr/bin/env python3
"""
UK job sponsorship agent. Scans several job sources across several job scopes and
alerts (Telegram / email / console) for NEW jobs that:
  - pay at least MIN_SALARY,
  - are not closing within MIN_DAYS_LEFT days,
  - and state that visa sponsorship is available.

Sources: NHS Jobs (XML feed), Reed (API), Adzuna (API).
Setup:   pip install requests
Secrets/env vars: TG_TOKEN, TG_CHAT, REED_API_KEY, ADZUNA_APP_ID, ADZUNA_APP_KEY
(a source whose keys are missing is skipped automatically)
"""
import os, re, sqlite3, smtplib, time, html
from datetime import datetime, date
import xml.etree.ElementTree as ET
from email.message import EmailMessage
import requests
from urllib.parse import urljoin, quote

# ---------------- CONFIG ----------------
MIN_SALARY = 50_000        # top of the advertised range must reach this (GBP/year)
MIN_DAYS_LEFT = 10         # ignore jobs closing sooner than this
ALERT_MAYBE = True         # also alert when sponsorship is mentioned but unclear (flagged "verify")
HEARTBEAT = True           # Telegram summary after every scan
DELAY = 1.2                # seconds between requests
DB_PATH = "seen_jobs.db"
SOURCES = ["nhs", "reed", "adzuna"]   # searched once per keyword below
STANDALONE_SOURCES = ["justice"]      # searched once per scan with their own search terms
JUSTICE_SEARCHES = ["Prison officer"] # Ministry of Justice / HMPPS careers site
# Per-source salary floor. Prison officer adverts only show bands like "£30,001 to £40,000",
# so the global MIN_SALARY would hide every one of them.
MIN_SALARY_BY_SOURCE = {"justice": 0}
# Per-scope salary floor. Healthcare support roles (e.g. healthcare assistants) can be
# sponsored at a lower salary than other jobs, so Healthcare uses a lower floor.
# All other scopes use MIN_SALARY. Source overrides above take priority.
MIN_SALARY_BY_SCOPE = {"Healthcare": 25_000}

# Job scopes -> search keywords. Edit freely; fewer keywords = faster, fewer API calls.
SCOPES = {
    "Tech": ["IT support", "service desk", "systems administrator", "devops engineer",
             "infrastructure engineer", "software engineer", "application analyst",
             "cyber security", "data engineer"],
    "Healthcare": ["healthcare assistant", "healthcare support worker", "nursing assistant",
                   "nurse", "radiographer", "pharmacist", "physiotherapist",
                   "occupational therapist", "biomedical scientist", "paramedic",
                   "midwife", "operating department practitioner"],
    "Engineering": ["civil engineer", "mechanical engineer", "electrical engineer",
                    "structural engineer", "project engineer"],
    "Finance & Business": ["accountant", "finance manager", "financial analyst",
                           "internal auditor", "project manager", "business analyst"],
    "Education & Research": ["lecturer", "research fellow", "research scientist"],
    "Public sector & Justice": ["probation officer", "policy officer", "caseworker",
                               "social worker", "prison"],
}

HEADERS = {"User-Agent": "personal-job-alert-agent/2.0"}
TG_TOKEN, TG_CHAT = os.getenv("TG_TOKEN"), os.getenv("TG_CHAT")
REED_KEY = os.getenv("REED_API_KEY")
ADZ_ID, ADZ_KEY = os.getenv("ADZUNA_APP_ID"), os.getenv("ADZUNA_APP_KEY")
SMTP_HOST, SMTP_USER, SMTP_PASS, MAIL_TO = (os.getenv(k) for k in
    ("SMTP_HOST", "SMTP_USER", "SMTP_PASS", "MAIL_TO"))

# ---------------- SPONSORSHIP CLASSIFIER ----------------
NEGATIVE = [re.compile(p, re.I) for p in [      # sponsorship clearly NOT available
    r"\b(?:unable|not able|cannot(?!\s+guarantee)|can't|can not|unlikely)\b[^.]{0,80}sponsor",
    r"\b(?:do|does|will|would)\s*n[o']t\s+(?:(?:currently|be|able|to|offer|provide|issue|consider|accept|visa)\s+){0,5}sponsor",
    r"sponsor\w*[^.]{0,60}\b(?:not (?:available|offered|possible|provided)|unavailable|unlikely|cannot be)",
    r"\bno (?:visa )?sponsorship",
    r"visas? cannot be sponsored",
    r"without (?:the )?(?:need for )?(?:visa )?sponsorship",
    r"\b(?:not|no longer) requir\w*[^.]{0,20}sponsorship",
    r"not (?:currently )?(?:a )?(?:licen[cs]ed )?sponsor\b",
]]
SOFT_NEGATIVE = [re.compile(p, re.I) for p in [  # "possible but not guaranteed" -> verify
    r"sponsor\w*[^.]{0,60}not guaranteed",
    r"(?:cannot|can't|can not|no) guarantee[^.]{0,40}sponsor",
]]
POSITIVE = [re.compile(p, re.I) for p in [
    r"visa sponsorship (?:is |may be |will be |can be )?(?:available|offered|provided|considered)",
    r"sponsorship (?:is |may be |will be |can be )?(?:available|offered|provided)",
    r"\b(?:can|will|able to|happy to|willing to|may|do|does) (?:\w+ ){0,3}sponsor\b",
    r"certificate of sponsorship",
    r"licen[cs]ed sponsor",
    r"(?:welcome|encourage|consider)\w*[^.]{0,60}requir\w*[^.]{0,20}sponsorship",
]]
MENTION = re.compile(r"\bsponsor", re.I)


def classify(text: str) -> str:
    """'no' | 'yes' | 'maybe' | 'none'"""
    if any(p.search(text) for p in NEGATIVE):
        return "no"
    if any(p.search(text) for p in POSITIVE):
        return "yes"
    if any(p.search(text) for p in SOFT_NEGATIVE) or MENTION.search(text):
        return "maybe"
    return "none"


# ---------------- HELPERS ----------------
def strip_html(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def parse_date(s):
    s = (s or "").strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%d/%m/%Y",
                "%d %B %Y", "%d %b %Y", "%d-%b-%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)  # ISO with trailing junk
    return datetime.strptime(m.group(1), "%Y-%m-%d").date() if m else None


def max_salary(text: str) -> float:
    nums = [float(n.replace(",", "")) for n in re.findall(r"£\s*([\d,]+(?:\.\d+)?)", text or "")]
    nums = [n for n in nums if n >= 1000]  # ignore hourly rates
    return max(nums) if nums else 0.0


def floor_for(source, scope):
    """Minimum salary for a source/scope combination."""
    if source in MIN_SALARY_BY_SOURCE:
        return MIN_SALARY_BY_SOURCE[source]
    return MIN_SALARY_BY_SCOPE.get(scope, MIN_SALARY)


def seen_table(scope):
    """Scopes with their own salary floor keep their own 'seen' list, so jobs rejected earlier
    under a higher floor are re-checked rather than ignored forever."""
    if scope in MIN_SALARY_BY_SCOPE:
        return "seen_" + re.sub(r"\W+", "_", scope.lower()).strip("_")
    return "seen_v2"


def http_get(url, **kw):
    r = requests.get(url, headers=HEADERS, timeout=30, **kw)
    r.raise_for_status()
    return r


def fetch_advert_text(url):
    return strip_html(http_get(url).text)


# ---------------- SOURCES ----------------
# Each yields dicts: title, employer, salary_text, salary_max, url, closing(date|None),
# fetch_text (callable returning the advert's full text)

def src_nhs(kw, floor=0):
    r = http_get("https://www.jobs.nhs.uk/api/v1/search_xml",
                 params={"keyword": kw, "keywordFields": "title", "limit": 100,
                         "sort": "publicationDateDesc"})
    for v in ET.fromstring(r.content).iter("vacancyDetails"):
        g = lambda t: (v.findtext(t) or "").strip()
        url = g("url")
        yield {"title": g("title"), "employer": g("employer") or g("employerName"),
               "salary_text": g("salary"), "salary_max": max_salary(g("salary")),
               "url": url, "closing": parse_date(g("closeDate")),
               "fetch_text": lambda u=url: fetch_advert_text(u)}


def src_reed(kw, floor=0):
    if not REED_KEY:
        raise RuntimeError("REED_API_KEY not set")
    auth = (REED_KEY, "")
    r = http_get("https://www.reed.co.uk/api/1.0/search", auth=auth,
                 params={"keywords": f"{kw} visa sponsorship", "minimumSalary": floor,
                         "resultsToTake": 100})
    for j in r.json().get("results", []):
        top = j.get("maximumSalary") or j.get("minimumSalary") or 0
        jid = j["jobId"]
        yield {"title": j.get("jobTitle", ""), "employer": j.get("employerName", ""),
               "salary_text": f"£{j.get('minimumSalary')} - £{j.get('maximumSalary')}",
               "salary_max": float(top), "url": j.get("jobUrl") or f"https://www.reed.co.uk/jobs/{jid}",
               "closing": parse_date(j.get("expirationDate")),
               "fetch_text": lambda i=jid: strip_html(
                   http_get(f"https://www.reed.co.uk/api/1.0/jobs/{i}", auth=auth)
                   .json().get("jobDescription", ""))}


def src_adzuna(kw, floor=0):
    if not (ADZ_ID and ADZ_KEY):
        raise RuntimeError("ADZUNA keys not set")
    r = http_get("https://api.adzuna.com/v1/api/jobs/gb/search/1",
                 params={"app_id": ADZ_ID, "app_key": ADZ_KEY, "results_per_page": 50,
                         "what": kw, "what_phrase": "visa sponsorship",
                         "salary_min": floor, "max_days_old": 30, "sort_by": "date",
                         "content-type": "application/json"})
    for j in r.json().get("results", []):
        predicted = str(j.get("salary_is_predicted", "0")) == "1"
        top = 0 if predicted else (j.get("salary_max") or j.get("salary_min") or 0)
        snippet, url = strip_html(j.get("description", "")), j.get("redirect_url", "")

        def get_text(u=url, s=snippet):
            try:  # the landing page often has the full advert; fall back to the snippet
                return s + " " + fetch_advert_text(u)
            except Exception:
                return s
        yield {"title": j.get("title", ""), "employer": (j.get("company") or {}).get("display_name", ""),
               "salary_text": f"£{j.get('salary_min')} - £{j.get('salary_max')}",
               "salary_max": float(top), "url": url, "closing": None, "fetch_text": get_text}


def src_justice(term, floor=0):
    """Ministry of Justice / HMPPS careers site (Avature). Paged 6 jobs at a time."""
    base = "https://jobs.justice.gov.uk/careers/SearchJobs/" + quote(term)
    offset, total, seen = 0, None, set()
    for _ in range(40):  # hard page cap
        url = base if offset == 0 else f"{base}/?jobRecordsPerPage=6&jobOffset={offset}"
        page = http_get(url).text
        if total is None:
            m = re.search(r"of\s+(\d+)\s+results", page)
            total = int(m.group(1)) if m else 0
        anchors = [(m.start(), urljoin(url, html.unescape(m.group(1))), strip_html(m.group(2)))
                   for m in re.finditer(r'<a[^>]+href="([^"]*careers/JobDetail/[^"]+)"[^>]*>(.*?)</a>',
                                        page, re.S | re.I)]
        uniq, first = [], set()
        for pos, href, title in anchors:
            if href not in first and title:
                first.add(href)
                uniq.append((pos, href, title))
        if not uniq or all(h in seen for _, h, _ in uniq):
            break
        for i, (pos, href, title) in enumerate(uniq):
            seen.add(href)
            block = strip_html(page[pos: uniq[i + 1][0] if i + 1 < len(uniq) else len(page)])
            sal = re.search(r"Salary:\s*(.*?)\s*(?:Business Unit|Closing Date|Working Pattern|$)", block)
            unit = re.search(r"Business Unit:\s*(.*?)\s*(?:Closing Date|Working Pattern|$)", block)
            close = re.search(r"Closing Date:\s*(\d{1,2}-[A-Za-z]{3}-\d{4})", block)
            sal_text = sal.group(1) if sal else ""
            yield {"title": title, "employer": "HMPPS / MoJ" + (f" - {unit.group(1)}" if unit else ""),
                   "salary_text": sal_text, "salary_max": max_salary(sal_text), "url": href,
                   "closing": parse_date(close.group(1)) if close else None,
                   "fetch_text": lambda u=href: fetch_advert_text(u)}
        offset += 6
        if total and offset >= total:
            break
        time.sleep(DELAY)


SOURCE_FUNCS = {"nhs": src_nhs, "reed": src_reed, "adzuna": src_adzuna, "justice": src_justice}

# ---------------- ALERTS ----------------
def send_telegram(text):
    if TG_TOKEN and TG_CHAT:
        try:
            requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          data={"chat_id": TG_CHAT, "text": text[:4000]}, timeout=15)
        except Exception as e:
            print(f"telegram failed: {e}")


def notify(job, verdict, source, scope):
    flag = "✅ Sponsorship stated" if verdict == "yes" else "⚠️ Sponsorship mentioned - VERIFY"
    left = f"{(job['closing'] - date.today()).days} days left" if job["closing"] else "closing date not listed"
    msg = (f"{flag}\n[{scope} | {source}]\n{job['title']}\n{job['employer']}\n"
           f"Salary: {job['salary_text']}\nCloses: {job['closing'] or 'unknown'} ({left})\n{job['url']}")
    print(msg + "\n")
    send_telegram(msg)
    if SMTP_HOST and SMTP_USER and SMTP_PASS and MAIL_TO:
        m = EmailMessage()
        m["Subject"], m["From"], m["To"] = f"Job: {job['title']}", SMTP_USER, MAIL_TO
        m.set_content(msg)
        with smtplib.SMTP_SSL(SMTP_HOST, 465) as s:
            s.login(SMTP_USER, SMTP_PASS)
            s.send_message(m)


# ---------------- MAIN ----------------
def main():
    db = sqlite3.connect(DB_PATH)
    for t in {seen_table(sc) for sc in list(SCOPES) + ["Prison & Justice"]}:
        db.execute(f"CREATE TABLE IF NOT EXISTS {t} (url TEXT PRIMARY KEY)")
    seen_now = set()
    all_sources = SOURCES + STANDALONE_SOURCES
    stats = {s: {"checked": 0, "alerts": 0, "errors": 0} for s in all_sources}
    disabled = set()

    def mark(url, scope):
        db.execute(f"INSERT OR IGNORE INTO {seen_table(scope)} VALUES (?)", (url,))
        db.commit()

    def process(job, source, scope):
        url = job["url"]
        if not url or url in seen_now:
            return
        seen_now.add(url)
        if db.execute(f"SELECT 1 FROM {seen_table(scope)} WHERE url=?", (url,)).fetchone():
            return
        stats[source]["checked"] += 1
        too_soon = job["closing"] and (job["closing"] - date.today()).days < MIN_DAYS_LEFT
        if job["salary_max"] < floor_for(source, scope) or too_soon:
            mark(url, scope)
            return
        time.sleep(DELAY)
        try:
            text = job["fetch_text"]()
        except Exception as e:
            print(f"advert fetch failed {url}: {e}")
            return  # retry next run
        verdict = classify(text)
        if verdict == "yes" or (verdict == "maybe" and ALERT_MAYBE):
            notify(job, verdict, source, scope)
            stats[source]["alerts"] += 1
        mark(url, scope)

    def run(source, term, scope):
        if source in disabled:
            return
        try:
            jobs = list(SOURCE_FUNCS[source](term, floor_for(source, scope)))
        except RuntimeError as e:        # missing API key: skip this source entirely
            print(f"[{source}] disabled: {e}")
            disabled.add(source)
            return
        except Exception as e:
            print(f"[{source}/{term}] fetch failed: {e}")
            stats[source]["errors"] += 1
            return
        finally:
            time.sleep(DELAY)
        for job in jobs:
            process(job, source, scope)

    for scope, keywords in SCOPES.items():
        for kw in keywords:
            for source in SOURCES:
                run(source, kw, scope)
    for source in STANDALONE_SOURCES:
        for term in JUSTICE_SEARCHES:
            run(source, term, "Prison & Justice")
    db.close()

    if HEARTBEAT:
        lines = [f"{s}: {v['checked']} new adverts, {v['alerts']} alerts, {v['errors']} errors"
                 + (" (disabled - missing key)" if s in disabled else "") for s, v in stats.items()]
        send_telegram("✅ Job scan done\n" + "\n".join(lines))


if __name__ == "__main__":
    main()
