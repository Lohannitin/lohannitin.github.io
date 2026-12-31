#!/usr/bin/env python3
"""Refresh assets/data/scholar.json from Nitin Lohan's public Google Scholar profile.

Run by .github/workflows/scholar.yml every day, on demand, and whenever
publications.html changes. The website reads the JSON file to show citations,
h-index, i10-index, citations per year, "Cited by" counts per paper and papers
that are on Google Scholar but not yet listed on the site.

Where the data comes from:
- If the SERPAPI_KEY environment variable is set (a GitHub Actions secret), the
  profile is read through SerpApi's Google Scholar Author API. Google Scholar
  refuses requests from GitHub's servers (HTTP 403), so this is the dependable
  route for the scheduled workflow.
- Otherwise the public profile page is read directly. The script reads Google
  Scholar's robots.txt first and fetches only URLs the rules allow (RFC 9309
  matching: longest rule wins, Allow wins ties). A refusal (HTTP 403/429 or a
  CAPTCHA) is respected: no retries, no workarounds.

How it behaves:
- Every successful read is saved with its time ("checked_at"), so the site can
  show when it was last synced even if no number moved. "updated" is the day the
  data last changed.
- With --skip-if-synced-today the script stops before contacting any server if
  the data was already read today (Indian time). The workflow starts several
  times a day because GitHub delays or drops scheduled runs; this keeps it to
  one read, and one SerpApi search, per day.
- If the source refuses or fails, the previous data is kept. The run fails once
  the last successful read is more than MAX_STALE_DAYS days ago, so a short
  outage stays quiet but a longer one shows up as a failed workflow run.
- If the page loads but its layout is not what the parser expects, the run
  fails and prints diagnostics, because the parser then needs updating.

Usage:
  python .github/scholar/update.py             # fetch and update the JSON
  python .github/scholar/update.py --dry-run   # fetch and report, write nothing
  python .github/scholar/update.py --html saved_profile.html --dry-run
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

SCHOLAR_USER = "yQdDY5QAAAAJ"
EXPECTED_NAME = "Lohan"  # sanity check: the profile we parse must be this one
BASE = "https://scholar.google.com"
PROFILE_URL = f"{BASE}/citations?user={SCHOLAR_USER}&hl=en"
# The plain profile page first (it lists 20 papers); the longer list only if needed.
CANDIDATE_URLS = [PROFILE_URL, f"{PROFILE_URL}&pagesize=100"]
SERPAPI_URL = "https://serpapi.com/search.json"

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_PATH = REPO_ROOT / "assets" / "data" / "scholar.json"
PUBS_HTML = REPO_ROOT / "publications.html"

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))  # "today" means the day in India
MAX_STALE_DAYS = 3
RETRY_WAITS = (20, 60)  # seconds between attempts after a network or server error
RETRYABLE_STATUS = {500, 502, 503, 504}
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
IN_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"


class Blocked(Exception):
    """Scholar refused or challenged the request; try again on a later run."""


class ParseError(Exception):
    """The page loaded but did not look like the expected profile."""


# --------------------------------------------------------------------------- logging

def annotate(level: str, message: str, title: str = "") -> None:
    """Print a message; inside GitHub Actions also raise it as an annotation."""
    if IN_ACTIONS:
        flat = message.replace("%", "%25").replace("\r", "").replace("\n", "%0A")
        prefix = f"::{level} title={title}::" if title else f"::{level}::"
        print(prefix + flat)
    else:
        print(f"[{level}] {title + ': ' if title else ''}{message}")


# --------------------------------------------------------------------------- robots.txt

def parse_robots(text: str) -> list[tuple[list[str], list[tuple[bool, str]]]]:
    """Split robots.txt into groups of (user-agents, [(allow?, path pattern)])."""
    groups: list[tuple[list[str], list[tuple[bool, str]]]] = []
    agents: list[str] = []
    rules: list[tuple[bool, str]] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            if rules:  # a user-agent line after rules starts a new group
                groups.append((agents, rules))
                agents, rules = [], []
            agents.append(value.lower())
        elif key in ("allow", "disallow") and agents:
            rules.append((key == "allow", value))
    if agents:
        groups.append((agents, rules))
    return groups


def _rule_regex(pattern: str) -> re.Pattern:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    regex = "".join(".*" if ch == "*" else re.escape(ch) for ch in body)
    return re.compile(regex + ("$" if anchored else ""))


def robots_allows(groups, path: str, agent: str = "*") -> bool:
    """RFC 9309: rules of the matching group(s); the longest match wins, Allow wins ties."""
    agent = agent.lower()
    rules = [r for agents, rs in groups if agent in agents for r in rs]
    if not rules and agent != "*":
        rules = [r for agents, rs in groups if "*" in agents for r in rs]
    best: tuple[int, bool] | None = None
    for allow, pattern in rules:
        if not pattern:  # an empty Disallow allows everything
            continue
        if _rule_regex(pattern).match(path):
            if best is None or len(pattern) > best[0] or (len(pattern) == best[0] and allow):
                best = (len(pattern), allow)
    return True if best is None else best[1]


def path_of(url: str) -> str:
    parts = urlsplit(url)
    return parts.path + ("?" + parts.query if parts.query else "")


# --------------------------------------------------------------------------- fetching

def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    return session


def looks_blocked(response: requests.Response) -> bool:
    """A challenge page instead of the profile. Only judged when the profile table is absent,
    so words like 'captcha' in the normal page's scripts cannot cause a false alarm."""
    if "/sorry/" in response.url or "consent.google" in response.url:
        return True
    text = response.text
    if "gsc_rsb_st" in text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in
               ("captcha", "unusual traffic", "not a robot", "automated queries"))


def describe(response) -> str:
    """Status, page title and the start of the text, for the run log."""
    soup = BeautifulSoup(response.text or "", "html.parser")
    title = _text(soup.title) if soup.title else ""
    snippet = " ".join(soup.get_text(" ", strip=True).split())[:160]
    status = f"HTTP {response.status_code}" if response.status_code != 200 else "challenge page"
    return f"{status} at {response.url}; page title {title!r}; text {snippet!r}"


def fetch(session: requests.Session, url: str) -> requests.Response:
    """GET the page. A refusal (403, 429, CAPTCHA) raises Blocked at once: no retries.
    Network and server errors are retried after RETRY_WAITS."""
    problem = ""
    for attempt in range(len(RETRY_WAITS) + 1):
        if attempt:
            time.sleep(RETRY_WAITS[attempt - 1])
        try:
            response = session.get(url, timeout=30)
        except requests.RequestException as exc:
            problem = f"network error: {exc}"
            continue
        if response.status_code == 200 and not looks_blocked(response):
            return response
        problem = describe(response)
        if response.status_code not in RETRYABLE_STATUS:
            break
    raise Blocked(problem)


def allowed_profile_urls(session: requests.Session) -> list[str]:
    """The candidate URLs that robots.txt allows, in order of preference."""
    try:
        response = session.get(f"{BASE}/robots.txt", timeout=30)
    except requests.RequestException as exc:
        raise Blocked(f"could not read robots.txt: {exc}") from exc
    if 400 <= response.status_code < 500:
        groups = []  # RFC 9309: an unavailable robots.txt allows everything
    elif response.status_code == 200:
        groups = parse_robots(response.text)
    else:
        raise Blocked(f"robots.txt answered HTTP {response.status_code}")
    urls = [url for url in CANDIDATE_URLS if robots_allows(groups, path_of(url))]
    print(f"robots.txt: HTTP {response.status_code}; allowed: {urls or 'none'}")
    if not urls:
        raise PermissionError("Google Scholar's robots.txt does not allow fetching the profile page")
    return urls


def read_direct(session: requests.Session) -> tuple[dict, str]:
    """Read the public profile page (and the 100-paper page only if 20 rows came back)."""
    urls = allowed_profile_urls(session)
    html = fetch(session, urls[0]).text
    try:
        profile = parse_profile(html)
    except ParseError as exc:
        raise ParseError(f"{exc}. {_diagnose(html)}") from exc
    if len(profile["publications"]) >= 20 and len(urls) > 1:
        try:
            profile = parse_profile(fetch(session, urls[1]).text)
        except (Blocked, ParseError) as exc:
            annotate("warning", f"Only the first 20 papers were read ({exc})", "Scholar")
    return profile, urls[0]


# --------------------------------------------------------------------------- SerpApi

def read_serpapi(session: requests.Session, key: str) -> tuple[dict, str]:
    """Read the profile through SerpApi's Google Scholar Author API."""
    params = {"engine": "google_scholar_author", "author_id": SCHOLAR_USER,
              "hl": "en", "num": 100, "api_key": key}
    try:
        response = session.get(SERPAPI_URL, params=params, timeout=60)
    except requests.RequestException as exc:
        raise Blocked(f"SerpApi network error: {str(exc).replace(key, '***')}") from None
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code != 200 or data.get("error"):
        message = str(data.get("error") or response.text[:160]).replace(key, "***")
        raise Blocked(f"SerpApi HTTP {response.status_code}: {message}")
    try:
        return parse_serpapi(data), "SerpApi Google Scholar Author API"
    except ParseError as exc:  # show the shape we got, so the parser can be adjusted
        shape = json.dumps(data.get("cited_by"))[:300].replace(key, "***")
        raise ParseError(f"{exc}. Response keys: {sorted(data)}; cited_by: {shape}") from None


def parse_serpapi(data: dict) -> dict:
    author = data.get("author") or {}
    cited_by = data.get("cited_by") or {}
    names = {"citations": "citations", "h_index": "h_index", "i10_index": "i10_index"}
    metrics: dict = {}
    since = None
    for row in cited_by.get("table") or []:
        for key, values in (row or {}).items():
            if key not in names or not isinstance(values, dict):
                continue
            recent_key = next((k for k in values if str(k).startswith("since_")), None)
            metrics[names[key]] = {"all": _int(str(values.get("all", 0))),
                                   "recent": _int(str(values.get(recent_key, 0))) if recent_key else 0}
            if recent_key and _int(recent_key):
                since = _int(recent_key)
    if set(metrics) != set(names.values()):
        raise ParseError(f"SerpApi citation table not recognised (found {sorted(metrics)})")
    metrics["recent_since"] = since

    per_year = sorted(({"year": _int(str(g.get("year"))), "citations": _int(str(g.get("citations", 0)))}
                       for g in cited_by.get("graph") or [] if _int(str(g.get("year")))),
                      key=lambda g: g["year"])

    publications = []
    for article in data.get("articles") or []:
        year = _int(str(article.get("year") or ""))
        venue = str(article.get("publication") or "")
        # SerpApi repeats the year at the end of the venue, or ", 0" when Scholar has no year.
        venue = re.sub(rf",\s*{year or 0}\s*$", "", venue)
        cites = article.get("cited_by") or {}
        publications.append({
            "title": str(article.get("title") or ""),
            "authors": str(article.get("authors") or ""),
            "venue": venue,
            "year": year or None,
            "citations": _int(str(cites.get("value") or 0)),
            "url": _link(article.get("link")),
            "cites_url": _link(cites.get("link")),
        })
    if not publications:
        raise ParseError("SerpApi returned no articles")
    return {"name": str(author.get("name") or ""), "affiliation": str(author.get("affiliations") or ""),
            "metrics": metrics, "citations_per_year": per_year, "publications": publications}


# --------------------------------------------------------------------------- parsing

def _int(text: str) -> int:
    digits = re.sub(r"[^\d]", "", text or "")
    return int(digits) if digits else 0


def _text(el) -> str:
    return el.get_text(" ", strip=True) if el is not None else ""


def _link(href: str | None) -> str | None:
    """Absolute Scholar URL, or None for empty and javascript: placeholders."""
    if not href or href.strip().lower().startswith("javascript"):
        return None
    url = urljoin(BASE + "/", href.strip())
    return url if url.startswith(BASE + "/") else None


def parse_profile(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")

    name = _text(soup.find(id="gsc_prf_in"))
    if not name:
        raise ParseError("profile name (#gsc_prf_in) not found")
    affiliation = _text(soup.find(class_="gsc_prf_il"))

    table = soup.find(id="gsc_rsb_st")
    if table is None:
        raise ParseError("citation table (#gsc_rsb_st) not found")
    keys = {"citations": "citations", "h-index": "h_index", "i10-index": "i10_index"}
    metrics: dict = {}
    for row in table.find_all("tr"):
        values = [_int(_text(td)) for td in row.find_all("td", class_="gsc_rsb_std")]
        label = _text(row.find("td")).lower()
        if len(values) == 2 and label in keys:
            metrics[keys[label]] = {"all": values[0], "recent": values[1]}
    if set(metrics) != set(keys.values()):
        raise ParseError(f"citation table rows not recognised (found {sorted(metrics)})")
    since = None
    for th in table.find_all("th"):
        match = re.search(r"\b(19|20)\d{2}\b", _text(th))
        if match:
            since = int(match.group(0))
    metrics["recent_since"] = since

    per_year = _parse_histogram(soup)

    publications = []
    for row in soup.select("tr.gsc_a_tr"):
        link = row.select_one("a.gsc_a_at")
        if link is None:
            continue
        for hidden in row.select(".gs_oph"):  # ", 2025" copies shown only on narrow screens
            hidden.decompose()
        grays = row.select("div.gs_gray")
        cite_link = row.select_one("a.gsc_a_ac")
        year_text = _text(row.select_one("span.gsc_a_h"))
        publications.append({
            "title": _text(link),
            "authors": _text(grays[0]) if grays else "",
            "venue": _text(grays[1]) if len(grays) > 1 else "",
            "year": int(year_text) if year_text.isdigit() else None,
            "citations": _int(_text(cite_link)),
            "url": _link(link.get("data-href") or link.get("href")),
            "cites_url": _link(cite_link.get("href")) if cite_link is not None else None,
        })
    if not publications:
        raise ParseError("no publication rows (tr.gsc_a_tr) found")

    return {"name": name, "affiliation": affiliation, "metrics": metrics,
            "citations_per_year": per_year, "publications": publications}


def _parse_histogram(soup) -> list[dict]:
    """Citations per year from the bar chart. Years without a bar count as 0."""
    years = [int(t) for t in (_text(s) for s in soup.select("span.gsc_g_t")) if t.isdigit()]
    counts = {year: 0 for year in years}
    bars = soup.select("a.gsc_g_a")
    for position, bar in enumerate(bars):
        value = _int(_text(bar.select_one(".gsc_g_al")))
        match = re.search(r"as_ylo=(\d{4})", bar.get("href", ""))
        if match:
            counts[int(match.group(1))] = value
            continue
        # Older markup: z-index:N means the N-th bar counted from the right.
        z = re.search(r"z-index:\s*(\d+)", bar.get("style", ""))
        if z and years and int(z.group(1)) <= len(years):
            counts[years[-int(z.group(1))]] = value
        elif len(bars) == len(years):
            counts[years[position]] = value
    return [{"year": year, "citations": counts[year]} for year in sorted(counts)]


# --------------------------------------------------------------------------- matching with the site

def norm_title(title: str) -> str:
    text = re.sub(r"[\W_]+", " ", title.lower())
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return " ".join(text.split())


def titles_match(a: str, b: str) -> bool:
    na, nb = norm_title(a), norm_title(b)
    if not na or not nb:
        return False
    shorter, longer = sorted((na, nb), key=len)
    if len(shorter) >= 30 and shorter in longer:  # Scholar sometimes appends the venue
        return True
    return SequenceMatcher(None, na, nb).ratio() >= 0.9


def site_cards(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    cards = []
    for article in soup.select("article.pub[id]"):
        heading = article.find("h3")
        if heading is not None:
            cards.append({"id": article["id"], "title": _text(heading)})
    return cards


def link_to_site(publications: list[dict], cards: list[dict]) -> dict:
    """Give each Scholar entry a site_id (or None) and summarise per card."""
    by_id: dict[str, dict] = {}
    for pub in publications:
        best_id, best_score = None, 0.0
        for card in cards:
            if titles_match(pub["title"], card["title"]):
                score = SequenceMatcher(None, norm_title(pub["title"]), norm_title(card["title"])).ratio()
                if score > best_score:
                    best_id, best_score = card["id"], score
        pub["site_id"] = best_id
        if best_id is None:
            continue
        entry = by_id.setdefault(best_id, {"citations": 0, "cites_url": None, "entries": 0, "_top": -1})
        entry["citations"] += pub["citations"]  # duplicates on Scholar are added together
        entry["entries"] += 1
        if pub["cites_url"] and pub["citations"] > entry["_top"]:
            entry["cites_url"], entry["_top"] = pub["cites_url"], pub["citations"]
    for entry in by_id.values():
        del entry["_top"]

    new, seen = [], set()
    for pub in publications:
        key = norm_title(pub["title"])
        if pub["site_id"] is None and key not in seen:
            seen.add(key)
            new.append({k: pub[k] for k in ("title", "authors", "venue", "year", "citations", "url", "cites_url")})
    new.sort(key=lambda p: (-(p["year"] or 0), -p["citations"]))

    on_scholar = set(by_id)
    return {
        "by_id": dict(sorted(by_id.items())),
        "new": new,
        "not_on_scholar": [c["id"] for c in cards if c["id"] not in on_scholar],
        "publication_count": len(cards) + len(new),
    }


# --------------------------------------------------------------------------- output

def build_data(profile: dict, cards: list[dict], now: dt.datetime, existing: dict | None) -> dict:
    site = link_to_site(profile["publications"], cards)
    data = {
        "source": "Google Scholar",
        "profile_url": PROFILE_URL,
        "checked_at": now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updated": india_day(now).isoformat(),
        "profile": {"name": profile["name"], "affiliation": profile["affiliation"]},
        "metrics": profile["metrics"],
        "citations_per_year": profile["citations_per_year"],
        "publications": profile["publications"],
        "site": site,
    }
    if existing and existing.get("updated") and content_of(data) == content_of(existing):
        data["updated"] = existing["updated"]  # nothing moved: keep the day of the last change
    return data


def content_of(data: dict) -> dict:
    """The data without its dates."""
    return {k: v for k, v in data.items() if k not in ("checked_at", "updated")}


def india_day(moment: dt.datetime) -> dt.date:
    return moment.astimezone(IST).date()


def load_existing(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def last_sync(existing: dict | None) -> dt.datetime | None:
    """When the saved data was last read. Files from before "checked_at" only have a day."""
    if not existing:
        return None
    try:
        return dt.datetime.fromisoformat(existing["checked_at"])
    except (KeyError, TypeError, ValueError):
        pass
    try:
        return dt.datetime.combine(dt.date.fromisoformat(existing["updated"]), dt.time(), IST)
    except (KeyError, TypeError, ValueError):
        return None


def in_india(moment: dt.datetime) -> str:
    return moment.astimezone(IST).strftime("%d %b %Y, %H:%M IST")


def summary_lines(data: dict) -> list[str]:
    m = data["metrics"]
    site = data["site"]
    lines = [
        f"Synced {in_india(dt.datetime.fromisoformat(data['checked_at']))}; data last changed {data['updated']}",
        f"Profile: {data['profile']['name']} ({data['profile']['affiliation']})",
        f"Citations {m['citations']['all']} (since {m['recent_since']}: {m['citations']['recent']}), "
        f"h-index {m['h_index']['all']}, i10-index {m['i10_index']['all']}",
        "Citations per year: " + ", ".join(f"{y['year']}: {y['citations']}" for y in data["citations_per_year"]),
        f"Scholar entries: {len(data['publications'])}; matched to site cards: "
        + ", ".join(f"{k}={v['citations']}" + (f" ({v['entries']} entries)" if v['entries'] > 1 else "")
                    for k, v in site["by_id"].items()),
        f"Not on the site yet: {len(site['new'])}"
        + "".join(f"\n  - {p['title']} ({p['year']}, cited {p['citations']})" for p in site["new"]),
        f"Site papers not found on Scholar: {', '.join(site['not_on_scholar']) or 'none'}",
        f"Publication count shown on the site: {site['publication_count']}",
    ]
    return lines


def write_step_summary(lines: list[str], status: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"### Google Scholar update: {status}\n\n")
        for line in lines:
            handle.write(f"- {line}\n" if not line.startswith("  ") else f"  {line.strip()}\n")


# --------------------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="fetch and report, but write nothing")
    parser.add_argument("--html", type=Path, help="parse a saved profile page instead of fetching")
    parser.add_argument("--serpapi-json", type=Path, help="parse a saved SerpApi response instead of fetching")
    parser.add_argument("--pubs-html", type=Path, default=PUBS_HTML)
    parser.add_argument("--data", type=Path, default=DATA_PATH)
    parser.add_argument("--skip-if-synced-today", action="store_true",
                        help="stop at once if the data was already read today (Indian time)")
    parser.add_argument("--now", type=dt.datetime.fromisoformat, default=dt.datetime.now(dt.timezone.utc))
    args = parser.parse_args(argv)

    existing = load_existing(args.data)
    synced = last_sync(existing)
    if args.skip_if_synced_today and synced and india_day(synced) == india_day(args.now):
        annotate("notice", f"Already synced today, at {in_india(synced)}. Nothing to do.", "Google Scholar data")
        return 0
    key = os.environ.get("SERPAPI_KEY", "").strip()
    try:
        if args.html:
            html = args.html.read_text(encoding="utf-8")
            source = str(args.html)
            try:
                profile = parse_profile(html)
            except ParseError as exc:
                raise ParseError(f"{exc}. {_diagnose(html)}") from exc
        elif args.serpapi_json:
            profile, source = parse_serpapi(json.loads(args.serpapi_json.read_text(encoding="utf-8"))), str(args.serpapi_json)
        elif key:
            profile, source = read_serpapi(make_session(), key)
        else:
            profile, source = read_direct(make_session())
        if EXPECTED_NAME.lower() not in profile["name"].lower():
            raise ParseError(f"unexpected profile name {profile['name']!r}")
    except Blocked as exc:
        age = (india_day(args.now) - india_day(synced)).days if synced else None
        hint = "" if key else (" Google Scholar refuses requests from GitHub's servers; add a SERPAPI_KEY "
                               "repository secret to read the profile through SerpApi instead.")
        if age is None or age > MAX_STALE_DAYS:
            annotate("error", f"Could not read the profile ({exc}). "
                              f"{'There is no saved data yet' if age is None else f'The last sync was {age} days ago'}."
                              f"{hint}", "Scholar blocked")
            return 1
        annotate("warning", f"Could not read the profile ({exc}); keeping the data synced on "
                            f"{in_india(synced)}.{hint}", "Scholar blocked")
        return 0
    except PermissionError as exc:
        annotate("error", str(exc), "robots.txt")
        return 1
    except ParseError as exc:
        annotate("error", f"Could not read the profile: {exc}", "Scholar layout changed?")
        return 1

    cards = site_cards(args.pubs_html.read_text(encoding="utf-8"))
    data = build_data(profile, cards, args.now, existing)
    lines = summary_lines(data)
    print(f"Fetched {source}")
    for line in lines:
        print(line)
    annotate("notice", "\n".join(lines), "Google Scholar data")

    if args.dry_run:
        write_step_summary(lines, "dry run (nothing written)")
        return 0
    args.data.parent.mkdir(parents=True, exist_ok=True)
    args.data.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    changed = existing is None or content_of(data) != content_of(existing)
    status = "synced, data changed" if changed else f"synced, no change since {data['updated']}"
    write_step_summary(lines, status)
    print(f"{status}; wrote {args.data}")
    return 0


def _diagnose(html: str) -> str:
    soup = BeautifulSoup(html or "", "html.parser")
    title = _text(soup.title) if soup.title else "(none)"
    flags = {key: (key in html) for key in ("gsc_prf_in", "gsc_rsb_st", "gsc_a_tr", "gsc_g_a", "gsc_a_at")}
    return f"Page title: {title!r}; length {len(html)}; markers present: {flags}"


if __name__ == "__main__":
    sys.exit(main())
