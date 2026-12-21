#!/usr/bin/env python3
"""Scan the career pages that the weekly feed can't read on its own.

jobs.json (written by the Alert_Web job) lists, under "manual", employers that
have no machine-readable feed. This script visits each of those pages, works
out which applicant-tracking system (ATS) is behind it, and reads the openings
from that system's public API. When no known ATS is found it falls back to
schema.org JobPosting data in the page, then to job-looking links, rendering
the page in a headless browser when the plain HTML is empty.

Output:
  manual_jobs.json  roles found in the last WINDOW_DAYS, plus a per-employer report
  scan_state.json   first-seen date of every role URL, so undated roles age out
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
JOBS_FILE = ROOT / "jobs.json"
OUT_FILE = ROOT / "manual_jobs.json"
STATE_FILE = ROOT / "scan_state.json"
OVERRIDES_FILE = Path(__file__).resolve().parent / "overrides.json"

WINDOW_DAYS = int(os.environ.get("WINDOW_DAYS", "7"))
BIG_EMPLOYER = 25          # above this many openings, keep only geo/data roles
STATE_KEEP_DAYS = 120      # forget URLs not seen for this long
TIMEOUT = 25
BUDGET_MIN = float(os.environ.get("SCAN_BUDGET_MIN", "40"))   # stop the browser pass after this
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/126.0 Safari/537.36")

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA, "Accept-Language": "en;q=0.9,*;q=0.5"})

# --------------------------------------------------------------------------- tagging

GEO_RE = re.compile(
    r"\b(gis|geo ?spatial|geo-?information|geomatic|earth observation|remote sensing|"
    r"\bsar\b|insar|radar|lidar|photogramm|cartograph|mapping|maps?\b|satellite|imagery|"
    r"hydrograph|bathymetr|surveyor|survey(ing)?|gnss|geodes|spatial|copernicus|"
    r"sentinel|hyperspectral|multispectral|optical payload|ground segment|eo\b|"
    r"geoint|esri|arcgis|qgis|terrain|land cover|land use|geolog|geophys|"
    r"geotechn|cadast|topograph|aerial|drone|uav|point cloud)", re.I)
DATA_RE = re.compile(
    r"\b(data (scien|engineer|analy|architect|manag|platform)|machine learning|\bml\b|"
    r"\bai\b|artificial intelligence|deep learning|computer vision|analytics|"
    r"statistic|python|big data|mlops|llm)", re.I)


def tag_for(title: str) -> str:
    if GEO_RE.search(title or ""):
        return "geo"
    if DATA_RE.search(title or ""):
        return "data"
    return "other"


# --------------------------------------------------------------------------- helpers

def clean(text) -> str:
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def iso_date(value) -> str:
    """Best-effort YYYY-MM-DD from ISO strings, epoch ms, or RFC-822 dates."""
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)):
        secs = value / 1000 if value > 1e11 else value
        return dt.datetime.fromtimestamp(secs, dt.timezone.utc).date().isoformat()
    s = str(value).strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return m.group(0)
    try:
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(s).date().isoformat()
    except Exception:
        pass
    m = re.match(r"(\d{1,2})[./](\d{1,2})[./](\d{4})", s)   # 21.12.2026 / 21/12/2026
    if m:
        d, mo, y = (int(x) for x in m.groups())
        try:
            return dt.date(y, mo, d).isoformat()
        except ValueError:
            return ""
    return ""


def get(url, **kw):
    kw.setdefault("timeout", TIMEOUT)
    r = SESSION.get(url, **kw)
    r.raise_for_status()
    return r


def job(title, url, location="", date="", remote=None):
    return {"title": clean(title), "url": url, "location": clean(location),
            "date": iso_date(date), "remote": remote}


def join_locs(*parts):
    out = []
    for p in parts:
        p = clean(p)
        if p and p not in out:
            out.append(p)
    return ", ".join(out)


# --------------------------------------------------------------------------- ATS readers
# Each reader takes the slug/ids found in the page and returns a list of job dicts.

def ats_greenhouse(slug):
    data = get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs").json()
    return [job(j.get("title"), j.get("absolute_url"),
                (j.get("location") or {}).get("name", ""),
                j.get("first_published") or j.get("updated_at"))
            for j in data.get("jobs", [])]


def ats_lever(slug):
    out = []
    for host in ("api.lever.co", "api.eu.lever.co"):
        try:
            data = get(f"https://{host}/v0/postings/{slug}?mode=json").json()
        except requests.HTTPError:
            continue
        for j in data:
            cat = j.get("categories") or {}
            locs = cat.get("allLocations") or [cat.get("location", "")]
            wt = (j.get("workplaceType") or "").lower()
            out.append(job(j.get("text"), j.get("hostedUrl"), "; ".join(filter(None, locs)),
                           j.get("createdAt"), True if wt == "remote" else None))
        if out:
            break
    return out


def ats_ashby(slug):
    data = get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}").json()
    out = []
    for j in data.get("jobs", []):
        locs = [j.get("location", "")] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
        addr = ((j.get("address") or {}).get("postalAddress") or {}).get("addressCountry", "")
        out.append(job(j.get("title"), j.get("jobUrl"), join_locs("; ".join(filter(None, locs)), addr),
                       j.get("publishedAt"), True if j.get("isRemote") else None))
    return out


def ats_workable(slug):
    r = SESSION.post(f"https://apply.workable.com/api/v3/accounts/{slug}/jobs",
                     json={"query": "", "location": [], "department": [], "worktype": [], "remote": []},
                     timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for j in r.json().get("results", []):
        loc = j.get("location") or {}
        locs = [join_locs(l.get("city"), l.get("country")) for l in j.get("locations") or []] or \
               [join_locs(loc.get("city"), loc.get("country"))]
        out.append(job(j.get("title"), f"https://apply.workable.com/{slug}/j/{j.get('shortcode')}/",
                       "; ".join(filter(None, locs)), j.get("published"),
                       True if j.get("remote") or j.get("workplace") == "remote" else None))
    return out


def ats_smartrecruiters(slug):
    out, offset = [], 0
    while offset < 1000:
        data = get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                   params={"limit": 100, "offset": offset}).json()
        for j in data.get("content", []):
            loc = j.get("location") or {}
            out.append(job(j.get("name"),
                           f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}",
                           loc.get("fullLocation") or join_locs(loc.get("city"), loc.get("country")),
                           j.get("releasedDate"), True if loc.get("remote") else None))
        offset += 100
        if offset >= data.get("totalFound", 0):
            break
    return out


def ats_recruitee(slug):
    data = get(f"https://{slug}.recruitee.com/api/offers/").json()
    return [job(j.get("title"), j.get("careers_url"),
                j.get("location") or join_locs(j.get("city"), j.get("country")),
                j.get("published_at") or j.get("created_at"),
                True if j.get("remote") else None)
            for j in data.get("offers", [])]


def ats_personio(slug):
    for tld in ("de", "com"):
        try:
            r = get(f"https://{slug}.jobs.personio.{tld}/xml")
        except requests.RequestException:
            continue
        root = ET.fromstring(r.content)
        out = []
        for p in root.iter("position"):
            pid = p.findtext("id")
            out.append(job(p.findtext("name"), f"https://{slug}.jobs.personio.{tld}/job/{pid}",
                           p.findtext("office"), p.findtext("createdAt")))
        return out
    return []


def ats_teamtailor(host):
    r = get(f"https://{host}/jobs.rss")
    root = ET.fromstring(r.content)
    out = []
    for it in root.iter("item"):
        loc = ""
        for child in it:
            if child.tag.endswith("location") or child.tag.endswith("city"):
                loc = join_locs(loc, child.text or "".join(c.text or "" for c in child))
        out.append(job(it.findtext("title"), it.findtext("link"), loc, it.findtext("pubDate")))
    return out


def ats_bamboohr(slug):
    data = get(f"https://{slug}.bamboohr.com/careers/list", headers={"Accept": "application/json"}).json()
    out = []
    for j in data.get("result", []):
        loc = j.get("location") or {}
        ats_loc = j.get("atsLocation") or {}
        out.append(job(j.get("jobOpeningName"), f"https://{slug}.bamboohr.com/careers/{j.get('id')}",
                       join_locs(loc.get("city"), loc.get("state"), ats_loc.get("country")),
                       "", True if j.get("isRemote") else None))
    return out


def ats_breezy(slug):
    data = get(f"https://{slug}.breezy.hr/json").json()
    out = []
    for j in data:
        loc = j.get("location") or {}
        out.append(job(j.get("name"), j.get("url"),
                       loc.get("name") or join_locs(loc.get("city"), (loc.get("country") or {}).get("name")),
                       j.get("published_date"), True if loc.get("is_remote") else None))
    return out


def ats_pinpoint(host):
    data = get(f"https://{host}/postings.json").json()
    out = []
    for j in data.get("data", []):
        loc = j.get("location") or {}
        out.append(job(j.get("title"), j.get("url"), loc.get("name") or join_locs(loc.get("city"), loc.get("province")),
                       "", True if (j.get("workplace_type") or "").lower() == "remote" else None))
    return out


def ats_workday(host, tenant, site):
    base = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    out, offset = [], 0
    while offset < 600:
        for attempt in range(4):
            r = SESSION.post(base, json={"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": ""},
                             headers={"Accept": "application/json"}, timeout=TIMEOUT)
            if r.status_code != 429:
                break
            time.sleep(6 * (attempt + 1))
        r.raise_for_status()
        data = r.json()
        posts = data.get("jobPostings", [])
        for j in posts:
            posted = (j.get("postedOn") or "").lower()
            date = ""
            today = dt.date.today()
            if "today" in posted:
                date = today.isoformat()
            elif "yesterday" in posted:
                date = (today - dt.timedelta(days=1)).isoformat()
            else:
                m = re.search(r"(\d+)\+? days", posted)
                if m:
                    date = (today - dt.timedelta(days=int(m.group(1)))).isoformat()
            out.append(job(j.get("title"), f"https://{host}/{site}{j.get('externalPath', '')}",
                           j.get("locationsText"), date))
        offset += 20
        if not posts or offset >= data.get("total", 0):
            break
    return out


def ats_icims(base):
    """iCIMS search pages: the listing lives in an iframe-able page."""
    out, seen = [], set()
    for page in range(0, 10):
        r = get(f"{base}/jobs/search", params={"pr": page, "in_iframe": 1, "ss": 1})
        soup = BeautifulSoup(r.text, "lxml")
        rows = soup.select(".iCIMS_JobsTable .row, li.iCIMS_JobCardItem, div.row")
        found = 0
        for a in soup.select("a[href*='/jobs/']"):
            href = a.get("href", "")
            if not re.search(r"/jobs/\d+/", href):
                continue
            href = href.split("?")[0]
            if href in seen:
                continue
            title = clean(a.get("title") or a.get_text(" "))
            title = re.sub(r"^Job Title\s*", "", title)
            if not title:
                continue
            seen.add(href)
            found += 1
            row = a.find_parent(class_=re.compile("row|JobCard")) or a.parent
            loc = ""
            if row:
                loc_el = row.find(class_=re.compile("location|header left", re.I))
                if loc_el:
                    loc = re.sub(r"^\s*Job Locations?\s*", "", clean(loc_el.get_text(" ")))
            out.append(job(title, href, loc))
        if not found or not rows:
            break
    return out


def ats_darwinbox(host):
    r = SESSION.get(f"https://{host}/ms/candidateapi/job", params={"page": 1, "limit": 200},
                    headers={"Accept": "application/json"}, timeout=TIMEOUT)
    r.raise_for_status()
    data = r.json()
    items = (data.get("message") or {}).get("jobs") if isinstance(data.get("message"), dict) else data.get("jobs")
    out = []
    for j in items or []:
        jid = j.get("id") or j.get("job_id")
        out.append(job(j.get("title") or j.get("designation"),
                       f"https://{host}/ms/candidate/careers/{jid}",
                       j.get("officelocation_show_arr") or j.get("location") or "",
                       j.get("created_on") or ""))
    return out


def ats_keka(host):
    r = SESSION.get(f"https://{host}/careers/api/organization/alljobs", timeout=TIMEOUT,
                    headers={"Accept": "application/json"})
    r.raise_for_status()
    out = []
    for j in r.json() or []:
        locs = j.get("jobLocations") or []
        loc = "; ".join(join_locs(l.get("city"), l.get("countryName") or l.get("country")) for l in locs)
        out.append(job(j.get("title"), f"https://{host}/careers/jobdetails/{j.get('id')}", loc,
                       j.get("publishedOn") or j.get("createdOn"),
                       True if j.get("isRemote") else None))
    return out


def ats_zoho(host, path):
    r = get(f"https://{host}{path}")
    out = []
    m = re.search(r"jobs\s*=\s*JSON\.parse\(\s*'(.+?)'\s*\)", r.text, re.S) or \
        re.search(r'name="jobs"\s+value="([^"]+)"', r.text)
    if m:
        raw = m.group(1).encode().decode("unicode_escape") if "JSON.parse" in m.group(0) else html.unescape(m.group(1))
        try:
            for j in json.loads(raw):
                jid = j.get("id")
                out.append(job(j.get("Posting_Title") or j.get("Job_Opening_Name"),
                               f"https://{host}/jobs/Careers/{jid}",
                               join_locs(j.get("City"), j.get("State"), j.get("Country")),
                               j.get("Date_Opened"), True if j.get("Remote_Job") else None))
        except ValueError:
            pass
    return out


# Patterns: (name, regex over the page's HTML/URLs, reader, how to turn the match into reader args)
ATS_PATTERNS = [
    ("Greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([A-Za-z0-9_-]+)"),
     ats_greenhouse, lambda m: (m.group(1),)),
    ("Greenhouse", re.compile(r"greenhouse\.io/embed/job_board(?:/js)?\?for=([A-Za-z0-9_-]+)"),
     ats_greenhouse, lambda m: (m.group(1),)),
    ("Lever", re.compile(r"jobs(?:\.eu)?\.lever\.co/([A-Za-z0-9_.-]+)"), ats_lever, lambda m: (m.group(1),)),
    ("Ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)"), ats_ashby, lambda m: (m.group(1),)),
    ("Workable", re.compile(r"apply\.workable\.com/(?:api/v\d/(?:accounts|widget/accounts)/)?([A-Za-z0-9_-]+)"),
     ats_workable, lambda m: (m.group(1),)),
    ("Workable", re.compile(r"([A-Za-z0-9-]+)\.workable\.com"), ats_workable, lambda m: (m.group(1),)),
    ("SmartRecruiters", re.compile(r"(?:careers|jobs)\.smartrecruiters\.com/([A-Za-z0-9_-]+)"),
     ats_smartrecruiters, lambda m: (m.group(1),)),
    ("Recruitee", re.compile(r"([A-Za-z0-9-]+)\.recruitee\.com"), ats_recruitee, lambda m: (m.group(1),)),
    ("Personio", re.compile(r"([A-Za-z0-9-]+)\.jobs\.personio\.(?:de|com)"), ats_personio, lambda m: (m.group(1),)),
    ("Teamtailor", re.compile(r"((?:[A-Za-z0-9-]+\.)+teamtailor\.com)"), ats_teamtailor, lambda m: (m.group(1),)),
    ("BambooHR", re.compile(r"([A-Za-z0-9-]+)\.bamboohr\.com"), ats_bamboohr, lambda m: (m.group(1),)),
    ("Breezy", re.compile(r"([A-Za-z0-9-]+)\.breezy\.hr"), ats_breezy, lambda m: (m.group(1),)),
    ("Pinpoint", re.compile(r"([A-Za-z0-9-]+\.pinpointhq\.com)"), ats_pinpoint, lambda m: (m.group(1),)),
    ("Workday", re.compile(r"([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)"),
     ats_workday, lambda m: (f"{m.group(1)}.{m.group(2)}.myworkdayjobs.com", m.group(1), m.group(3))),
    ("iCIMS", re.compile(r"(https://[A-Za-z0-9-]+\.icims\.com)"), ats_icims, lambda m: (m.group(1),)),
    ("Darwinbox", re.compile(r"([A-Za-z0-9-]+\.darwinbox\.in)"), ats_darwinbox, lambda m: (m.group(1),)),
    ("Keka", re.compile(r"([A-Za-z0-9-]+\.keka\.com)/careers"), ats_keka, lambda m: (m.group(1),)),
    ("Zoho Recruit", re.compile(r"([A-Za-z0-9-]+\.zohorecruit\.(?:com|in|eu))(/jobs/[A-Za-z0-9_-]+)?"),
     ats_zoho, lambda m: (m.group(1), m.group(2) or "/jobs/Careers")),
]

IGNORED_SLUGS = {"apply", "embed", "js", "jobs", "v0", "v1", "api", "www", "careers", "app", "static", "assets", "cdn",
                 "widget", "jobboard", "job_board"}


def detect_ats(text):
    """All distinct ATS candidates referenced in text, best first."""
    found, seen = [], set()
    for name, rx, reader, args in ATS_PATTERNS:
        for m in rx.finditer(text):
            a = args(m)
            if str(a[0]).lower() in IGNORED_SLUGS or (name == "Workday" and a[2].lower() in {"wday", "en-us"}):
                continue
            key = (name, tuple(str(x).lower() for x in a))
            if key not in seen:
                seen.add(key)
                found.append((name, reader, a))
    return found


# --------------------------------------------------------------------------- generic page readers

JOB_PATH_RE = re.compile(
    r"(/jobs?/|/careers?/.+|/vacanc|/vacature|/position|/opening|/opportunit|/stellen|/offre|/offerta|"
    r"/empleo|/job-detail|/jobdetail|/requisition|/apply/|/recruit|/karriere/.+|/lavora-con-noi/.+|"
    r"/job_|jobid=|job_id=|/join-us/.+|/work-with-us/.+|/current-openings/.+|/en/job)", re.I)
JOB_WORD_RE = re.compile(
    r"(engineer|scientist|analyst|developer|manager|specialist|officer|intern|lead|consultant|"
    r"director|coordinator|associate|technician|architect|researcher|expert|head of|advisor|"
    r"assistant|surveyor|designer|administrator|fellow|postdoc|phd|programmer|operator|planner|"
    r"geologist|hydrographer|executive|ingenieur|ingénieur|medewerker|adviseur|mitarbeiter|"
    r"stagiaire|tecnico|técnico|project|product|sales|account|representative)", re.I)
NOT_JOB_RE = re.compile(
    r"^(apply|apply now|view job|read more|learn more|see all|view all|all jobs|careers?|jobs?|"
    r"open positions|join us|home|contact|login|sign in|privacy|cookie|back|next|previous|more)$", re.I)
CAREER_LINK_RE = re.compile(
    r"(career|jobs?\b|vacanc|vacature|join[- ]?us|work[- ]?with[- ]?us|open (?:positions|roles)|"
    r"we'?re hiring|opportunit|stellen|karriere|emploi|recrut|lavora|werken bij|trabaja)", re.I)


def jobs_from_jsonld(soup, page_url):
    out = []
    for s in soup.find_all("script", type=re.compile("ld\\+json", re.I)):
        try:
            data = json.loads(s.string or s.get_text() or "")
        except ValueError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
                continue
            if not isinstance(node, dict):
                continue
            if "@graph" in node:
                stack.extend(node["@graph"] if isinstance(node["@graph"], list) else [node["@graph"]])
            if "JobPosting" in str(node.get("@type", "")):
                locs = node.get("jobLocation") or []
                locs = locs if isinstance(locs, list) else [locs]
                names = []
                for l in locs:
                    a = (l or {}).get("address") or {}
                    if isinstance(a, str):
                        names.append(a)
                    else:
                        c = a.get("addressCountry")
                        c = c.get("name") if isinstance(c, dict) else c
                        names.append(join_locs(a.get("addressLocality"), a.get("addressRegion"), c))
                remote = "TELECOMMUTE" in str(node.get("jobLocationType", "")).upper() or None
                if remote:
                    req = node.get("applicantLocationRequirements") or []
                    req = req if isinstance(req, list) else [req]
                    rn = [clean((r or {}).get("name")) for r in req if isinstance(r, dict)]
                    names.append("Remote" + (" (" + ", ".join(filter(None, rn)) + ")" if any(rn) else ""))
                out.append(job(node.get("title"), urljoin(page_url, node.get("url") or page_url),
                               "; ".join(filter(None, names)), node.get("datePosted"), remote))
    return out


def jobs_from_links(soup, page_url):
    host = urlparse(page_url).netloc.lower().removeprefix("www.")
    out, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"].strip())
        p = urlparse(href)
        if p.scheme not in ("http", "https"):
            continue
        h = p.netloc.lower().removeprefix("www.")
        if h != host and not h.endswith("." + host) and not host.endswith("." + h):
            continue
        if href.rstrip("/") == page_url.rstrip("/") or re.search(r"\.(pdf|jpe?g|png|docx?)$", p.path, re.I):
            continue
        # text of the link, or of a heading inside the card the link wraps
        heading = a.find(re.compile("^h[1-6]$"))
        text = clean((heading or a).get_text(" "))
        if not text or len(text) < 6 or len(text) > 140 or NOT_JOB_RE.match(text):
            continue
        if not (JOB_PATH_RE.search(p.path + "?" + p.query) and JOB_WORD_RE.search(text)):
            continue
        key = href.split("#")[0]
        if key in seen:
            continue
        seen.add(key)
        # location: a short sibling text that looks like a place
        loc = ""
        card = a if heading else a.find_parent(["li", "tr", "article", "div"])
        if card is not None:
            loc_el = card.find(class_=re.compile("location|city|place|ort|lieu", re.I))
            if loc_el:
                loc = clean(loc_el.get_text(" "))[:80]
        out.append(job(text, key, loc))
    return out


def career_links(soup, page_url):
    host = urlparse(page_url).netloc.lower().removeprefix("www.")
    links = []
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"].strip()).split("#")[0]
        text = clean(a.get_text(" "))
        if not CAREER_LINK_RE.search(text + " " + urlparse(href).path):
            continue
        h = urlparse(href).netloc.lower().removeprefix("www.")
        if href.rstrip("/") == page_url.rstrip("/"):
            continue
        same = h == host or h.endswith("." + host)
        if same or detect_ats(href):
            links.append(href)
    seen, out = set(), []
    for l in links:
        if l not in seen:
            seen.add(l)
            out.append(l)
    return out[:4]


# --------------------------------------------------------------------------- browser fallback

class Browser:
    """Lazy headless Chromium, used only for pages whose plain HTML is empty."""

    def __init__(self):
        self._pw = self._browser = None
        self.ok = os.environ.get("NO_BROWSER") != "1"

    def html(self, url):
        if not self.ok:
            return None, []
        try:
            if self._browser is None:
                from playwright.sync_api import sync_playwright
                self._pw = sync_playwright().start()
                self._browser = self._pw.chromium.launch()
            ctx = self._browser.new_context(user_agent=UA, locale="en-GB")
            page = ctx.new_page()
            requested = []
            page.on("request", lambda req: requested.append(req.url))
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass
            content = page.content()
            frames = [f.url for f in page.frames]
            ctx.close()
            return content, requested + frames
        except Exception as e:  # noqa: BLE001
            print(f"    browser failed for {url}: {e}", file=sys.stderr)
            return None, []

    def close(self):
        try:
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass


# --------------------------------------------------------------------------- per-employer scan

def try_ats(text):
    """Try each ATS referenced in text. Returns (source, jobs) of the first that answers."""
    errors = []
    for name, reader, args in detect_ats(text):
        try:
            jobs = reader(*args)
            return f"{name} ({args[0]})", jobs, None
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {type(e).__name__}")
    return None, None, "; ".join(errors) or None


def scan_page(url, browser, depth=0):
    """Returns (source, jobs, note)."""
    # the URL itself may be an ATS
    src, jobs, err = try_ats(url)
    if src:
        return src, jobs, None

    text, final, fetch_err = None, url, None
    try:
        r = get(url, allow_redirects=True)
        text, final = r.text, r.url
    except Exception as e:  # noqa: BLE001
        fetch_err = f"{type(e).__name__}: {str(e)[:120]}"

    if text:
        src, jobs, err = try_ats(final + "\n" + text)
        if src:
            return src, jobs, None
        soup = BeautifulSoup(text, "lxml")
        jobs = jobs_from_jsonld(soup, final) or jobs_from_links(soup, final)
        if jobs:
            return "Career page", jobs, None

    # JS-rendered page, or blocked to plain requests: render it
    rendered, requested = browser.html(url)
    if rendered:
        src, jobs, err = try_ats("\n".join(requested) + "\n" + rendered)
        if src:
            return src + " via browser", jobs, None
        soup = BeautifulSoup(rendered, "lxml")
        jobs = jobs_from_jsonld(soup, url) or jobs_from_links(soup, url)
        if jobs:
            return "Career page (rendered)", jobs, None
        if depth == 0:
            for link in career_links(soup, url)[:2]:
                s, j, n = scan_page(link, browser, depth=1)
                if j:
                    return s, j, None
        return None, [], "Page read, but no job listings found on it"
    if text and depth == 0:
        for link in career_links(BeautifulSoup(text, "lxml"), final):
            s, j, n = scan_page(link, browser, depth=1)
            if j:
                return s, j, None
        return None, [], "Page read, but no job listings found on it"
    return None, [], fetch_err or err or "Could not load the page"


def scan_employer(emp, overrides, browser):
    name, url = emp["name"], emp["url"]
    ov = overrides.get(name, {})
    if ov.get("skip"):
        return {"name": name, "url": url, "status": "skipped", "note": ov["skip"], "jobs": []}
    target = ov.get("url", url)
    started = time.time()
    try:
        src, jobs, note = scan_page(target, browser)
    except Exception as e:  # noqa: BLE001
        src, jobs, note = None, [], f"{type(e).__name__}: {str(e)[:120]}"
    jobs = [j for j in (jobs or []) if j["title"] and j["url"]]
    # dedupe on URL
    uniq = {}
    for j in jobs:
        uniq.setdefault(j["url"], j)
    jobs = list(uniq.values())
    for j in jobs:
        j["company"] = name
        j["tag"] = tag_for(j["title"])
    total = len(jobs)
    if total > BIG_EMPLOYER and not ov.get("keep_all"):
        jobs = [j for j in jobs if j["tag"] != "other"]
    status = "ok" if src else "failed"
    print(f"  {name}: {status} {src or ''} {total} roles ({len(jobs)} kept) {time.time() - started:.0f}s"
          + (f" — {note}" if note and not src else ""), file=sys.stderr)
    return {"name": name, "url": url, "status": status, "source": src, "found": total,
            "kept": len(jobs), "note": note if not src else None, "jobs": jobs}


# --------------------------------------------------------------------------- main

def main():
    today = dt.date.today()
    cutoff = (today - dt.timedelta(days=WINDOW_DAYS - 1)).isoformat()
    feed = json.loads(JOBS_FILE.read_text())
    employers = feed.get("manual", [])
    only = os.environ.get("ONLY")
    if only:
        employers = [e for e in employers if only.lower() in e["name"].lower()]
    overrides = json.loads(OVERRIDES_FILE.read_text()) if OVERRIDES_FILE.exists() else {}
    overrides.pop("_comment", None)
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    seen = state.get("seen", {})
    first_run = not seen

    t0 = time.time()
    print(f"Scanning {len(employers)} career pages", file=sys.stderr)
    browser = Browser()
    # network work in a thread pool; browser use is serialised by doing a second pass
    no_browser = Browser()
    no_browser.ok = False
    with cf.ThreadPoolExecutor(max_workers=8) as pool:
        reports = list(pool.map(lambda e: scan_employer(e, overrides, no_browser), employers))
    # second pass with a real browser for the pages that gave nothing
    retry = [i for i, r in enumerate(reports) if r["status"] == "failed"]
    print(f"Plain pass took {time.time() - t0:.0f}s; {len(retry)} pages go to the browser", file=sys.stderr)
    for i in retry:
        if not browser.ok:
            break
        if time.time() - t0 > BUDGET_MIN * 60:
            print("Time budget used up; remaining pages are retried tomorrow", file=sys.stderr)
            break
        reports[i] = scan_employer(employers[i], overrides, browser)
    browser.close()

    jobs = []
    stamp = today.isoformat()
    for rep in reports:
        for j in rep.pop("jobs"):
            first = seen.get(j["url"], {}).get("first", stamp)
            seen[j["url"]] = {"first": first, "last": stamp}
            j["first_seen"] = first
            j["via"] = "Career page scan"
            # roles with a real posting date use it; undated ones use the day we first saw them
            shown = j["date"] or first
            if shown >= cutoff:
                j["date"] = shown
                jobs.append(j)
    keep_after = (today - dt.timedelta(days=STATE_KEEP_DAYS)).isoformat()
    seen = {u: v for u, v in seen.items() if v.get("last", "") >= keep_after}

    jobs.sort(key=lambda j: (j["date"], j["company"]), reverse=True)
    ok = [r for r in reports if r["status"] == "ok"]
    out = {
        "generated_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "window_days": WINDOW_DAYS,
        "first_run": first_run,
        "totals": {"employers": len(reports), "scanned": len(ok),
                   "failed": sum(r["status"] == "failed" for r in reports),
                   "skipped": sum(r["status"] == "skipped" for r in reports),
                   "jobs": len(jobs)},
        "jobs": [{k: v for k, v in j.items() if v not in (None, "")} for j in jobs],
        "employers": sorted(reports, key=lambda r: (r["status"] != "failed", r["name"].lower())),
    }
    if not only:
        OUT_FILE.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n")
        STATE_FILE.write_text(json.dumps({"seen": seen}, ensure_ascii=False, sort_keys=True, indent=0) + "\n")
    else:
        print(json.dumps(out, indent=1, ensure_ascii=False)[:6000])
    print(f"Done: {len(ok)}/{len(reports)} pages read, {len(jobs)} roles in window", file=sys.stderr)


if __name__ == "__main__":
    main()
