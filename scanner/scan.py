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


def ats_adp(cid):
    url = ("https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1/"
           f"job-requisitions?cid={cid}&lang=en_US&locale=en_US&$top=200")
    data = get(url, headers={"Accept": "application/json"}).json()
    out = []
    for j in data.get("jobRequisitions", []):
        locs = []
        for l in j.get("requisitionLocations") or []:
            nc = l.get("nameCode") or {}
            addr = l.get("address") or {}
            locs.append(nc.get("shortName") or join_locs(addr.get("cityName"),
                                                         (addr.get("countrySubdivisionLevel1") or {}).get("codeValue"),
                                                         addr.get("country")))
        jid = j.get("itemID")
        out.append(job(j.get("requisitionTitle"),
                       f"https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid={cid}&jobId={jid}",
                       "; ".join(filter(None, locs)), j.get("postDate")))
    return out


def _slug_stems(name, url):
    """Likely board names for an employer, from its domain and its name."""
    host = urlparse(url).netloc.lower().removeprefix("www.")
    stem = host.split(".")[0]
    words = re.sub(r"\(.*?\)", "", name).lower()
    words = re.sub(r"[^a-z0-9 ]", " ", words).split()
    stems = [stem, "".join(words), "-".join(words)]
    out = []
    for x in stems:
        if len(x) >= 5 and x not in out and x not in {"careers", "career", "jobs", "about"}:
            out.append(x)
    return out[:3]


def _same_company(a, b):
    a = re.sub(r"[^a-z0-9]", "", (a or "").lower())
    b = re.sub(r"[^a-z0-9]", "", re.sub(r"\(.*?\)", "", b or "").lower())
    return bool(a and b) and (a in b or b in a or a[:6] == b[:6])


def guess_boards(name, url):
    """Try the common job systems under the employer's own name. Used only when nothing else worked."""
    domain_stem = urlparse(url).netloc.lower().removeprefix("www.").split(".")[0]
    for slug in _slug_stems(name, url):
        try:
            r = SESSION.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}", timeout=TIMEOUT)
            if r.ok and _same_company(r.json().get("name"), name):
                jobs = ats_greenhouse(slug)
                if jobs:
                    return f"Greenhouse ({slug})", jobs
        except Exception:  # noqa: BLE001
            pass
        try:
            r = SESSION.get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}", timeout=TIMEOUT)
            if r.ok and _same_company(r.json().get("name"), name):
                jobs = ats_workable(slug)
                if jobs:
                    return f"Workable ({slug})", jobs
        except Exception:  # noqa: BLE001
            pass
        # these APIs don't return the company name: only trust a slug taken from the employer's own domain
        if slug != domain_stem:
            continue
        for label, reader in (("Lever", ats_lever), ("Ashby", ats_ashby), ("Recruitee", ats_recruitee),
                              ("Personio", ats_personio), ("BambooHR", ats_bamboohr), ("Breezy", ats_breezy)):
            try:
                jobs = reader(slug)
                if jobs:
                    return f"{label} ({slug})", jobs
            except Exception:  # noqa: BLE001
                pass
    return None, []


def ats_rippling(slug):
    data = get(f"https://ats.rippling.com/api/v2/board/{slug}/jobs", params={"page": 0, "pageSize": 200}).json()
    items = data.get("items") if isinstance(data, dict) else data
    out = []
    for j in items or []:
        locs = j.get("locations") or j.get("workLocations") or []
        names = [l.get("name") if isinstance(l, dict) else str(l) for l in locs]
        out.append(job(j.get("name") or j.get("title"),
                       j.get("url") or f"https://ats.rippling.com/{slug}/jobs/{j.get('id')}",
                       "; ".join(filter(None, names)), j.get("createdOn") or ""))
    return out


def ats_oracle(host, site):
    """Oracle Recruiting Cloud (hcmUI/CandidateExperience)."""
    url = (f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true"
           f"&expand=requisitionList.secondaryLocations&finder=findReqs;siteNumber={site},"
           f"limit=200,sortBy=POSTING_DATES_DESC")
    data = get(url, headers={"Accept": "application/json"}).json()
    out = []
    for item in data.get("items", []):
        for j in item.get("requisitionList", []):
            locs = [j.get("PrimaryLocation", "")] + [l.get("Name", "") for l in j.get("secondaryLocations") or []]
            out.append(job(j.get("Title"),
                           f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{j.get('Id')}",
                           "; ".join(filter(None, locs)), j.get("PostedDate"),
                           True if "remote" in (j.get("WorkplaceType") or "").lower() else None))
    return out


GEO_SEARCH_TERMS = ["GIS", "geospatial", "remote sensing", "earth observation", "satellite", "SAR",
                    "lidar", "mapping", "survey", "hydrographic", "data scientist"]


def _phenom_jobs(text):
    m = re.search(r"phApp\.ddo\s*=\s*(\{.*?\});\s*(?:phApp|</script>)", text, re.S)
    if not m:
        return None, 0
    try:
        ddo = json.loads(m.group(1))
    except ValueError:
        return None, 0
    block = (ddo.get("eagerLoadRefineSearch") or {})
    return (block.get("data") or {}).get("jobs") or [], block.get("totalHits") or 0


def ats_phenom(base):
    """Phenom People career sites (careers.example.com/global/en/...)."""
    def page(params):
        r = get(f"{base}/search-results", params=params)
        return _phenom_jobs(r.text)

    def conv(j):
        loc = j.get("location") or j.get("cityStateCountry") or "; ".join(j.get("multi_location") or [])
        return job(j.get("title"), f"{base}/job/{j.get('jobSeqNo') or j.get('jobId')}",
                   loc, j.get("postedDate") or j.get("dateCreated"),
                   True if "remote" in json.dumps(j.get("workLocationType") or j.get("type") or "").lower() else None)

    jobs, total = page({"from": 0, "s": 1})
    if jobs is None:
        raise ValueError("no Phenom data")
    out = {}
    if total <= 120:
        offset = len(jobs)
        for j in jobs:
            out[j.get("jobSeqNo") or j.get("jobId")] = conv(j)
        while jobs and offset < total:
            jobs, _ = page({"from": offset, "s": 1})
            for j in jobs or []:
                out[j.get("jobSeqNo") or j.get("jobId")] = conv(j)
            offset += len(jobs or []) or 10
    else:
        # big employer: ask its own search for geo roles
        for term in GEO_SEARCH_TERMS:
            jobs, _ = page({"keywords": term, "from": 0, "s": 1})
            for j in jobs or []:
                out[j.get("jobSeqNo") or j.get("jobId")] = conv(j)
    return list(out.values())


def phenom_base(url):
    p = urlparse(url)
    m = re.match(r"^/([a-z]{2,6})/([a-z]{2})(?:/|$)", p.path)
    return f"{p.scheme}://{p.netloc}" + (f"/{m.group(1)}/{m.group(2)}" if m else "")


# Patterns: (name, regex over the page's HTML/URLs, reader, how to turn the match into reader args)
ATS_PATTERNS = [
    ("Greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([A-Za-z0-9_-]+)"),
     ats_greenhouse, lambda m: (m.group(1),)),
    ("Greenhouse", re.compile(r"greenhouse\.io/embed/job_board(?:/js)?\?for=([A-Za-z0-9_-]+)"),
     ats_greenhouse, lambda m: (m.group(1),)),
    ("Greenhouse", re.compile(r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_-]+)"),
     ats_greenhouse, lambda m: (m.group(1),)),
    ("ADP", re.compile(r"workforcenow\.adp\.com/[^\s\"']*?[?&]cid=([0-9a-f-]{36})"), ats_adp, lambda m: (m.group(1),)),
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
    ("Rippling", re.compile(r"ats\.rippling\.com/(?:api/v\d/board/)?([A-Za-z0-9_-]+)"), ats_rippling,
     lambda m: (m.group(1),)),
    ("Oracle", re.compile(r"([a-z0-9-]+\.fa\.[a-z0-9-]+\.oraclecloud\.com)/hcmUI/CandidateExperience/[a-z]{2}/sites/([A-Za-z0-9_]+)"),
     ats_oracle, lambda m: (m.group(1), m.group(2))),
    ("Zoho Recruit", re.compile(r"([A-Za-z0-9-]+\.zohorecruit\.(?:com|in|eu))(/jobs/[A-Za-z0-9_-]+)?"),
     ats_zoho, lambda m: (m.group(1), m.group(2) or "/jobs/Careers")),
]

IGNORED_SLUGS = {"career", "my-applications", "oneclick-ui", "oneclick", "candidate", "help", "support", "apply", "embed", "js", "jobs", "v0", "v1", "api", "www", "careers", "app", "static", "assets", "cdn",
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
# category / info pages that look like jobs: "Project managers", "PhD & Postdocs", "Internships"
PLURAL_ROLE_RE = re.compile(
    r"\b(engineers|scientists|analysts|developers|managers|specialists|officers|consultants|architects|"
    r"researchers|experts|technicians|designers|internships|postdocs|phds|graduates|students|"
    r"internationals|expats|professionals|roles|vacancies|positions|opportunities|careers)\b", re.I)
SINGULAR_ROLE_RE = re.compile(
    r"\b(engineer|scientist|analyst|developer|manager|specialist|officer|consultant|architect|researcher|"
    r"expert|technician|designer|intern|lead|director|coordinator|advisor|adviseur|surveyor|head)\b", re.I)
JUNK_TITLE_RE = re.compile(r"(inloggen|log ?in|sign ?in|register|secondment of experts|open positions \d{4}|"
                           r"^phd\b.*\b(engd|jobs)|programme for|^internships?$|unsolicited|spontaneous|"
                           r"job alert|talent (pool|community)|merit-based|^phd (and|&) post-?docs?$|recruitment (policy|process)$|"
                           r"^(working|life) at\b|^how (we|to) (hire|apply))", re.I)
JUNK_URL_RE = re.compile(r"(login|saml|signin|/top-roles/|/students?/|/graduates?/$|/faq|/benefits|/life-at|"
                         r"/our-people|/culture|/why-)", re.I)
NO_OPENINGS_RE = re.compile(
    r"(no (current |open |active |available )?(vacancies|openings|open positions|positions|job openings|jobs|"
    r"opportunities)( (are )?(available|open|at (the|this) (moment|time)))?|"
    r"(currently|presently) (have )?no (open|current|vacan)|not (currently )?(hiring|recruiting)|"
    r"there are (currently )?no (open|current|vacan)|no jobs? (found|available)|"
    r"keine (offenen |aktuellen )?(stellen|stellenangebote)|geen (openstaande )?vacatures|"
    r"aucune offre|nessuna posizione|no hay (ofertas|vacantes))", re.I)
# job-board hosts worth opening when a career page links or embeds them
BOARD_HOST_RE = re.compile(
    r"(jobvite\.com|applytojobs?\.|gohire\.io|screenloop\.com|hirehive|jobscore\.com|teamtailor\.com|careers-page\.com|hibob\.com|join\.com|softgarden\.(io|de)|"
    r"factorialhr\.com|homerun\.co|successfactors\.(com|eu)|sapsf\.(com|eu)|taleo\.net|"
    r"ultipro\.com|ukg\.net|adp\.com|paylocity\.com|dayforcehcm\.com|oraclecloud\.com|"
    r"avature\.net|myworkdaysite\.com|talent-soft\.com|talentsoft\.com|welcometothejungle\.com|"
    r"jobs\.gem\.com|dover\.com|wellfound\.com|freshteam\.com|manatal\.com|zohorecruit\.|"
    r"recruitcrm\.io|kenjo\.io|flatchr\.io|jobylon\.com|varbi\.com|reachmee\.com|"
    r"emply\.(net|com)|hr-manager\.net|jobbnorge\.no|webcruiter\.no|talentlink|"
    r"pageuppeople\.com|mercury\.com|clearcompany\.com|isolvedhire\.com|bullhorn|"
    r"cornerstoneondemand\.com|csod\.com|icims\.com|eightfold\.ai|phenompeople\.com|"
    r"keka\.com|darwinbox\.in|springrecruit|zwayam|naukri|freshworks)", re.I)
ANALYTICS_HOST_RE = re.compile(
    r"(google|gstatic|doubleclick|facebook|fbcdn|linkedin|licdn|twitter|x\.com|youtube|ytimg|vimeo|"
    r"hotjar|hubspot|hs-|cookiebot|onetrust|cookielaw|usercentrics|cloudflare|jsdelivr|unpkg|jquery|"
    r"fonts\.|typekit|newrelic|nr-data|segment|clarity\.ms|bing|cdn|wp\.com|gravatar|instagram|"
    r"recaptcha|sentry|matomo|piwik|mailchimp|intercom|zdassets|addthis|sharethis|tiktok|pinterest)", re.I)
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
        if h != host and not h.endswith("." + host) and not host.endswith("." + h) \
                and not BOARD_HOST_RE.search(h):
            continue
        if href.rstrip("/") == page_url.rstrip("/") or re.search(r"\.(jpe?g|png|docx?)$", p.path, re.I):
            continue
        # text of the link, or of a heading inside the card the link wraps
        heading = a.find(re.compile("^h[1-6]$"))
        text = clean((heading or a).get_text(" "))
        if not text or NOT_JOB_RE.match(text) or re.match(r"^(apply|view|read|learn|details|more)\b", text, re.I):
            # "Apply" / "Learn more" buttons: use the title of the card they sit in
            card = a.find_parent(["li", "article", "tr", "div"])
            hd = card.find(re.compile("^h[1-6]$")) if card is not None else None
            if hd is None:
                continue
            heading, text = hd, clean(hd.get_text(" "))
        if p.path.lower().endswith(".pdf"):
            # vacancy notices published as PDFs (common on government sites)
            if not re.search(r"(recruit|vacanc|advertis|post of|positions? of|walk-?in|engagement of)", text, re.I):
                continue
            if href.lower() not in seen:
                seen.add(href.lower())
                out.append(job(text[:140], href.split("#")[0]))
            continue
        if not text or len(text) < 6 or len(text) > 140 or NOT_JOB_RE.match(text):
            continue
        if not (JOB_PATH_RE.search(p.path + "?" + p.query) and JOB_WORD_RE.search(text)):
            continue
        if JUNK_TITLE_RE.search(text) or JUNK_URL_RE.search(p.path + "?" + p.query):
            continue
        if PLURAL_ROLE_RE.search(text) and not SINGULAR_ROLE_RE.search(text):
            continue
        key = href.split("#")[0]
        if key.lower() in seen:
            continue
        seen.add(key.lower())
        # location: a short sibling text that looks like a place
        loc = ""
        card = a if heading else a.find_parent(["li", "tr", "article", "div"])
        if card is not None:
            loc_el = card.find(class_=re.compile("location|city|place|ort|lieu", re.I))
            if loc_el:
                loc = clean(loc_el.get_text(" "))[:80]
        out.append(job(text, key, loc))
    return out


GOOD_LINK_RE = re.compile(r"(job|vacanc|vacature|opening|position|current|stellen|offres?|posizioni|"
                          r"recruit|opportunit|apply|join-?us|work-?with-?us|search)", re.I)
WEAK_LINK_RE = re.compile(r"(benefit|diversity|inclusi|life-at|culture|meet|people|staff|student|graduate|"
                          r"intern|partnership|contact|story|stories|values|faq|tender|training|safety|health|"
                          r"happiness|emirati|placement|education|programme|news|blog|event)", re.I)
LOCALE_PREFIX_RE = re.compile(r"^/(?!en\b)[a-z]{2}(?:-[a-z]{2})?/", re.I)


def career_links(soup, page_url):
    host = urlparse(page_url).netloc.lower().removeprefix("www.")
    page_locale = LOCALE_PREFIX_RE.match(urlparse(page_url).path)
    scored = {}
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"].strip()).split("#")[0]
        text = clean(a.get_text(" "))
        p = urlparse(href)
        if p.scheme not in ("http", "https") or href.rstrip("/") == page_url.rstrip("/"):
            continue
        if not CAREER_LINK_RE.search(text + " " + p.path + " " + p.netloc):
            continue
        h = p.netloc.lower().removeprefix("www.")
        same = h == host or h.endswith("." + host) or host.endswith("." + h)
        if not (same or detect_ats(href) or BOARD_HOST_RE.search(h)):
            continue
        score = 0
        score += 3 if GOOD_LINK_RE.search(text + " " + p.path) else 0
        score += 2 if (detect_ats(href) or BOARD_HOST_RE.search(h)) else 0
        score -= 4 if WEAK_LINK_RE.search(text + " " + p.path) else 0
        score -= 3 if (LOCALE_PREFIX_RE.match(p.path) and not page_locale) else 0
        score -= 1 if not same else 0
        scored[href] = max(score, scored.get(href, -99))
    ranked = sorted(scored, key=lambda u: -scored[u])
    return [u for u in ranked if scored[u] > -3][:4]


# --------------------------------------------------------------------------- browser fallback

# pages that refuse automated visitors; we report these rather than try to get past them
BOT_CHECK_RE = re.compile(r"(just a moment|checking your browser|attention required|security checkpoint|"
                          r"access denied|azure waf|verify you are human|403 forbidden|request could not be satisfied)",
                          re.I)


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
                self._browser = self._pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH") or None)
            ctx = self._browser.new_context(user_agent=UA, locale="en-GB")
            page = ctx.new_page()
            requested = []
            page.on("request", lambda req: requested.append(req.url))
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            try:
                page.wait_for_load_state("networkidle", timeout=12000)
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
    errors, empty = [], None
    for name, reader, args in detect_ats(text):
        try:
            jobs = reader(*args)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {type(e).__name__}")
            continue
        if jobs:
            return f"{name} ({args[0]})", jobs, None
        empty = empty or f"{name} ({args[0]})"
    if empty:
        return empty, [], None
    return None, None, "; ".join(errors) or None


def page_text(soup):
    for t in soup(["script", "style", "noscript"]):
        t.extract()
    return clean(soup.get_text(" "))


def outside_hosts(urls, page_url):
    host = urlparse(page_url).netloc.lower().removeprefix("www.")
    base = ".".join(host.split(".")[-2:])
    out = []
    for u in urls:
        h = urlparse(u).netloc.lower()
        if not h or h.endswith(base) or ANALYTICS_HOST_RE.search(h) or h in out:
            continue
        out.append(h)
    return out[:15]


def board_urls(soup, requested, page_url):
    """Embedded or linked job-board pages to open next (iframes first)."""
    cands = [urljoin(page_url, f.get("src", "")) for f in soup.find_all("iframe")]
    cands += [urljoin(page_url, a["href"]) for a in soup.find_all("a", href=True)]
    cands += [u for u in requested if not re.search(r"\.(js|css|png|jpe?g|svg|gif|woff2?|ico)(\?|$)", u)]
    out = []
    for u in cands:
        if BOARD_HOST_RE.search(urlparse(u).netloc) and u not in out and u.rstrip("/") != page_url.rstrip("/"):
            out.append(u)
    return out[:2]


def read_html(html_text, url, requested=()):
    """Everything we know how to read from one HTML page. Returns (source, jobs, info)."""
    blob = url + "\n" + "\n".join(requested) + "\n" + html_text
    src, jobs, err = try_ats(blob)
    if src:
        return src, jobs, {}
    if "phApp" in html_text:
        try:
            return f"Phenom ({urlparse(url).netloc})", ats_phenom(phenom_base(url)), {}
        except Exception as e:  # noqa: BLE001
            err = f"Phenom: {type(e).__name__}"
    soup = BeautifulSoup(html_text, "lxml")
    jobs = jobs_from_jsonld(soup, url) or jobs_from_links(soup, url)
    info = {"soup": soup, "err": err}
    if jobs:
        return "Career page", jobs, info
    return None, [], info


def scan_page(url, browser, depth=0, diag=None):
    """Returns (source, jobs, note). diag collects hints about pages that gave nothing."""
    diag = diag if diag is not None else {}
    src, jobs, err = try_ats(url)           # the URL itself may be an ATS
    if src:
        return src, jobs, None

    text, final = None, url
    try:
        r = get(url, allow_redirects=True)
        text, final = r.text, r.url
    except Exception as e:  # noqa: BLE001
        diag["fetch"] = f"{type(e).__name__}: {str(e)[:100]}"

    soup = None
    if text:
        src, jobs, info = read_html(text, final)
        if src:
            return src, jobs, None
        soup = info.get("soup")

    rendered, requested = browser.html(final if text else url)
    if rendered:
        src, jobs, info = read_html(rendered, final, requested)
        if src:
            return src + (" (rendered)" if src == "Career page" else " via browser"), jobs, None
        soup = info.get("soup") or soup
        diag["rendered"] = True
        diag["hosts"] = outside_hosts(requested + [f.get("src", "") for f in soup.find_all("iframe")], final)

    if soup is None:
        return None, [], diag.get("fetch") or "Could not load the page"

    title = soup.title.get_text(" ") if soup.title else ""
    text_all = page_text(soup)
    diag.setdefault("title", clean(title)[:80])
    diag.setdefault("chars", len(text_all))

    # an embedded or linked job board (iframe, Jobvite, SuccessFactors, ...)
    if depth == 0:
        for bu in board_urls(soup, requested if rendered else [], final):
            s_, j_, n_ = scan_page(bu, browser, depth=1, diag={})
            if j_:
                return s_ + " (linked board)", j_, None

    if BOT_CHECK_RE.search(diag.get("title", "")) or (diag.get("chars", 0) < 400 and BOT_CHECK_RE.search(text_all)):
        return None, [], "This site blocks automated visitors, so it has to be checked by hand"
    if rendered and NO_OPENINGS_RE.search(text_all):
        return "No openings listed", [], None

    if depth == 0:
        for link in career_links(soup, final)[:3]:
            sub = {}
            s_, j_, n_ = scan_page(link, browser, depth=1, diag=sub)
            if s_:
                return s_, j_, None
            diag.setdefault("followed", []).append(link)
    return None, [], "Page read, but no job listings found on it"


def scan_employer(emp, overrides, browser):
    name, url = emp["name"], emp["url"]
    ov = overrides.get(name, {})
    if ov.get("skip"):
        return {"name": name, "url": url, "status": "skipped", "note": ov["skip"], "jobs": []}
    target = ov.get("url", url)
    started = time.time()
    diag = {}
    try:
        src, jobs, note = scan_page(target, browser, diag=diag)
    except Exception as e:  # noqa: BLE001
        src, jobs, note = None, [], f"{type(e).__name__}: {str(e)[:120]}"
    if not src and browser.ok:
        gs, gj = guess_boards(name, url)
        if gs:
            src, jobs, note = gs + " (matched by name)", gj, None
    jobs = [j for j in (jobs or []) if j["title"] and j["url"]]
    # dedupe on URL
    uniq = {}
    for j in jobs:
        uniq.setdefault(j["url"], j)
    jobs = list(uniq.values())
    if src == "Career page" and not jobs:
        src, note = None, "Page read, but no job listings found on it"
    for j in jobs:
        j["company"] = name
        j["tag"] = tag_for(j["title"])
    total = len(jobs)
    if total > BIG_EMPLOYER and not ov.get("keep_all"):
        jobs = [j for j in jobs if j["tag"] != "other"]
    status = "ok" if src else "failed"
    print(f"  {name}: {status} {src or ''} {total} roles ({len(jobs)} kept) {time.time() - started:.0f}s"
          + (f" — {note}" if note and not src else ""), file=sys.stderr)
    rep = {"name": name, "url": url, "status": status, "source": src, "found": total,
           "kept": len(jobs), "note": note if not src else None, "jobs": jobs}
    if not src:
        rep["diag"] = diag
    return rep


# --------------------------------------------------------------------------- main

_WORKER_BROWSER = None


def _browser_job(args):
    """Runs in a worker process with its own Chromium."""
    emp, overrides, deadline = args
    global _WORKER_BROWSER
    if time.time() > deadline:
        return {"name": emp["name"], "url": emp["url"], "status": "failed", "source": None, "found": 0,
                "kept": 0, "note": "Not reached before this run's time limit; retried next run", "jobs": []}
    if _WORKER_BROWSER is None:
        _WORKER_BROWSER = Browser()
    return scan_employer(emp, overrides, _WORKER_BROWSER)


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
    if browser.ok and retry:
        import multiprocessing as mp
        deadline = t0 + BUDGET_MIN * 60
        with cf.ProcessPoolExecutor(max_workers=int(os.environ.get("BROWSERS", "4")),
                                    mp_context=mp.get_context("spawn")) as pool:
            done = pool.map(_browser_job, [(employers[i], overrides, deadline) for i in retry])
            for i, rep in zip(retry, done):
                reports[i] = rep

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
