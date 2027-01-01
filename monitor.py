import asyncio
import csv
import hashlib
import json
import os
import re
import sys
import time
from collections import deque
from datetime import date, timedelta
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import List, Optional
from urllib.parse import unquote, urldefrag, urljoin, urlparse

import requests
from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

# ---- Sites to monitor --------------------------------------------------------
# Each site can have its own settings. Only "url" is required.
#
# Crawling
#   url                    page to start from
#   link_must_contain      only follow links whose URL contains one of these
#                          strings ([] = follow every same-site link)
#   link_must_not_contain  never follow links containing these strings
#   link_exclude_regex     never follow links matching any of these regexes
#   max_depth              clicks deep from the start page (default 2)
#   max_pages              cap on pages crawled for this site (default 30)
#   browser_steps          things to do on the START page before reading it, e.g.
#                          {"select_option": "Ontario", "click_text": "Go",
#                           "wait_for_link": "detail.aspx"}
#                          (pick a dropdown choice, click a button by its text,
#                          then wait until MORE links containing that text appear
#                          than were on the page before the click; links that were
#                          already there are NOT followed)
#   row_cell_equals        on a start page that is a table, only follow links from
#                          rows where one cell is exactly this text
#   wait_for_css           for pages that fill in their list with JavaScript: wait until
#                          something matching this CSS selector exists before reading
#
# Which pages are sent to Gemini
#   criteria_profile       which criteria to apply: "location_only" = location + GP
#                          practice, no operatory requirement (default: all criteria)
#   evaluate_url_regex     only pages whose URL matches this regex are evaluated
#                          (listing pages, not menus or result lists). The other
#                          pages are still crawled to find links.
#   evaluate_start_page    when there is no evaluate_url_regex: also evaluate the
#                          start page (default True)
#
# Sold / conditionally sold / signed LOI filters (checked BEFORE Gemini is used)
#   skip_if_h1_matches     skip a page when its main heading matches this regex
#   skip_if_status_label   True = skip a page when the first "Status: ..." text on
#                          it says Sold or Conditionally Sold
#   status_image_suffix    the listing's status banner is an image whose file name
#                          ends with this text; the status is read from the file
#                          name and, if needed, from the picture itself
SITES: List[dict] = [
    {
        # Status (Active / Conditionally Sold / Sold) is in the 1024x628.png image.
        "url": "https://www.ppsales.com/listings/?jsf=epro-posts&tax=province:9",
        "link_must_contain": ["/listings/"],
        # the menu's plain "Listings" link shows every province, so never follow it
        "link_exclude_regex": [r"^https?://[^/]+/listings/?(\?.*)?$"],
        "evaluate_url_regex": r"/listings/ref-",
        "status_image_suffix": "1024x628.png",
        "max_pages": 60,
    },
    {
        # Status "(Signed LOI)", "(Conditionally Sold)" or "(Sold)" is in the page title.
        "url": "https://tierthree.ca/listings/?filters=%5B%5B%22practice-type%22%2C%2217360%22%5D%2C%5B%22province%22%2C%2217359%22%5D%5D",
        "link_must_contain": ["/listings/"],
        "link_must_not_contain": ["/fr/"],  # skip the French duplicate pages
        "evaluate_url_regex": r"/listings/[a-z]+\d+/?$",
        "skip_if_h1_matches": r"\b(?:signed\s+loi|conditionally\s+sold|sold)\b",
        "max_pages": 60,
    },
    {
        # Listing pages look like roicorp.com/listings/5316/ and show "Status: ...".
        "url": "https://roicorp.com/practices-for-sale/dental/?listing_practice_type=0&listing_location=103",
        "link_must_contain": ["/listings/"],
        "evaluate_url_regex": r"/listings/\d+",
        "skip_if_status_label": True,
        "max_pages": 40,
    },
    {
        "url": "https://listings.heapsanddoyle.com/?submit=1&province=ON&city&status&practice&revenue#results",
        "link_must_contain": [],  # same-host links only; menu links go to another host
        "link_must_not_contain": ["create-account", "terms"],
        "max_pages": 30,
    },
    {
        "url": "https://practice4sale.ca/practice-for-sale.aspx",
        "link_must_contain": ["detail.aspx"],
        "evaluate_url_regex": r"detail\.aspx",
        "criteria_profile": "location_only",  # these listings don't state an operatory count
        "browser_steps": {
            "select_option": "Ontario",      # dropdown choice
            "click_text": "Go",              # button to press afterwards
            "wait_for_link": "detail.aspx",  # wait until new detail links appear
        },
        "max_depth": 1,  # start page (after Go) -> detail pages
        "max_pages": 30,
    },
    {
        "url": "https://practiceops.dentistry.utoronto.ca/",
        "link_must_contain": ["/listing/"],
        "row_cell_equals": "Practice for sale",  # skip job ads, leases, office space...
        "evaluate_url_regex": r"/listing/\d+",
        "max_depth": 1,
        "max_pages": 80,
    },
    {
        # Ontario Dental Association Job & Ad Board, "Selling Practice" ads. The board is public
        # (a login is only needed to POST ads); the list is filled in by JavaScript.
        "url": "https://www.oda.ca/job-ad-board/?jobboard_type=selling-practice",
        "link_must_contain": ["/job-ad-board/job/"],
        "evaluate_url_regex": r"/job-ad-board/job/[^/?#]+",
        "wait_for_css": "a[href*='/job-ad-board/job/']",
        "max_depth": 1,
        "max_pages": 60,
    },
]

_CRITERIA_START = """
Find any items, listings, announcements, or updates that meet ALL of these conditions:
- It is a dental practice or clinic FOR SALE (not a job ad, lease, or office-space notice).
- It is still available: ignore any listing whose status or title says Sold, Conditionally
  Sold, or Signed LOI.
- It is located within about 50 km (straight line) of North York, Toronto. Qualifying cities:
  Toronto (all districts, including North York, Scarborough, Etobicoke, East York), Vaughan
  (Woodbridge, Concord, Maple, Thornhill), Richmond Hill, Markham (Unionville), Mississauga,
  Brampton, Pickering, Ajax, Whitby, Oshawa, Oakville, Milton, Halton Hills (Georgetown),
  Caledon (Bolton), King City, Aurora, Newmarket, East Gwillimbury, Bradford,
  Whitchurch-Stouffville, Uxbridge. Regional labels also qualify when they clearly point to
  those places: "GTA", "York Region", "Peel Region", "Durham Region (Pickering to Oshawa only)",
  "Halton Region (Oakville/Milton/Halton Hills only)".
- NOT qualifying: Burlington, Hamilton, Barrie, Orangeville, Georgina/Keswick, Innisfil,
  Bowmanville/Clarington, Niagara, Kitchener-Waterloo, London, Ottawa, and anything farther away.
"""
_CRITERIA_OPERATORIES = """- It needs at least 4 operatories, and the operatory count must be stated on the page.
"""
_CRITERIA_GP = """- It needs to be a GP/general dentist practice (not orthodontic, endodontic, periodontal,
  denture, or hygiene-only).
"""

# Default criteria: location + GP + at least 4 stated operatories.
CRITERIA = _CRITERIA_START + _CRITERIA_OPERATORIES + _CRITERIA_GP

# For sites whose listings don't state an operatory count (practice4sale.ca): location + GP only.
CRITERIA_LOCATION_ONLY = _CRITERIA_START + _CRITERIA_GP + (
    "- The number of operatories does NOT matter: never reject a listing because it states no\n"
    "  operatory count or fewer than 4.\n"
)

# A site picks one with "criteria_profile": "<name>" (no entry = the default CRITERIA).
CRITERIA_PROFILES = {"location_only": CRITERIA_LOCATION_ONLY}


def criteria_for(site: dict) -> str:
    return CRITERIA_PROFILES.get(site.get("criteria_profile"), CRITERIA)


def criteria_fingerprint(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]


MODEL_NAME = "gemini-3.5-flash-lite"

DEFAULT_MAX_DEPTH = 2
DEFAULT_MAX_PAGES = 30

# Links containing any of these are never followed, on any site.
GLOBAL_LINK_MUST_NOT_CONTAIN: List[str] = [
    "login", "logout", "register", "cart", "checkout", "wp-admin",
    "mailto:", "tel:", "javascript:",
]

SKIP_EXTENSIONS = (
    ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg",
    ".zip", ".doc", ".docx", ".xls", ".xlsx", ".mp4", ".css", ".js",
)

# Set True to skip any page that a site's robots.txt disallows for crawlers.
# (Some sites, e.g. roicorp.com, disallow automated access.)
RESPECT_ROBOTS_TXT = False

# Pause between Gemini calls (seconds), and how long to wait before one retry.
GEMINI_DELAY_SECONDS = 4.0
GEMINI_RETRY_WAIT_SECONDS = 20.0
# ------------------------------------------------------------------------------


class MatchItem(BaseModel):
    title: str = Field(description="Short title or summary of the matching item")
    details: str = Field(description="Key facts such as price, date, availability, or status")
    quote_or_context: str = Field(description="Brief supporting snippet from the page")


class PageEvaluation(BaseModel):
    has_match: bool = Field(description="True only if at least one item strictly meets CRITERIA")
    matches: List[MatchItem] = Field(default_factory=list)


class ImageStatus(BaseModel):
    status: str = Field(
        description="What the status banner in the image says: active, conditionally_sold, sold, or unknown"
    )


def normalize_url(url: str) -> str:
    """Drop #fragments so the same page isn't crawled twice."""
    return urldefrag(url.strip())[0]


def host_of(url: str) -> str:
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


# ---- Reading the raw HTML of a page ------------------------------------------
# crawl4ai's markdown drops short text (like "Status: Sold"), so status checks and
# link discovery use the page's raw HTML instead.

def _clean(text: str) -> str:
    return " ".join(unescape(text).split())


class PageParser(HTMLParser):
    """Collects links (with the images inside them), images, <h1> headings,
    table rows and the visible text of one page."""

    SKIP_TAGS = {"script", "style", "noscript", "template"}

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.anchors: list[tuple[str, list[str]]] = []  # (link, [image urls inside it])
        self.imgs: list[str] = []
        self.h1: list[str] = []
        self.rows: list[tuple[list[str], list[str]]] = []  # (cell texts, links in row)
        self._text: list[str] = []
        self._skip = 0
        self._a: dict | None = None
        self._h1: list[str] | None = None
        self._row: dict | None = None
        self._cell: list[str] | None = None

    @property
    def text(self) -> str:
        return _clean(" ".join(self._text))

    def _abs(self, value: str | None) -> str | None:
        value = (value or "").strip().replace("\\/", "/")
        if not value or value.startswith(("data:", "javascript:", "mailto:", "tel:", "#")):
            return None
        return urljoin(self.base_url, value)

    def _close_row(self) -> None:
        if self._row is not None:
            self.rows.append((self._row["cells"], self._row["hrefs"]))
        self._row = None
        self._cell = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in self.SKIP_TAGS:
            self._skip += 1
            return
        if tag == "a":
            href = self._abs(attrs.get("href"))
            self._a = {"href": href, "imgs": []}
            if href and self._row is not None:
                self._row["hrefs"].append(href)
        elif tag == "img":
            urls = []
            for key in ("src", "data-src", "data-lazy-src", "data-original", "data-lazy"):
                u = self._abs(attrs.get(key))
                if u:
                    urls.append(u)
            for key in ("srcset", "data-srcset", "data-lazy-srcset"):
                for part in (attrs.get(key) or "").split(","):
                    token = part.strip().split(" ")[0] if part.strip() else ""
                    u = self._abs(token)
                    if u:
                        urls.append(u)
            for u in urls:
                if u not in self.imgs:
                    self.imgs.append(u)
                if self._a is not None and u not in self._a["imgs"]:
                    self._a["imgs"].append(u)
        elif tag == "h1":
            self._h1 = []
        elif tag == "tr":
            self._close_row()
            self._row = {"cells": [], "hrefs": []}
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in self.SKIP_TAGS:
            if self._skip:
                self._skip -= 1
            return
        if tag == "a":
            if self._a is not None and self._a["href"]:
                self.anchors.append((self._a["href"], self._a["imgs"]))
            self._a = None
        elif tag == "h1":
            if self._h1 is not None:
                text = _clean(" ".join(self._h1))
                if text:
                    self.h1.append(text)
            self._h1 = None
        elif tag in ("td", "th"):
            if self._cell is not None and self._row is not None:
                self._row["cells"].append(_clean(" ".join(self._cell)))
            self._cell = None
        elif tag == "tr":
            self._close_row()

    def handle_data(self, data):
        if self._skip:
            return
        text = data.strip()
        if not text:
            return
        self._text.append(text)
        if self._h1 is not None:
            self._h1.append(text)
        if self._cell is not None:
            self._cell.append(text)


def parse_page(html: str, base_url: str) -> PageParser:
    parser = PageParser(base_url)
    try:
        parser.feed(html or "")
        parser.close()
    except Exception as exc:  # malformed HTML: keep whatever was collected
        print(f"[WARN] HTML parsing problem on {base_url}: {exc}")
    parser._close_row()
    return parser


# ---- Sold / conditionally sold / signed LOI checks ---------------------------

SOLD_WORDS_RE = re.compile(r"\b(?:conditionally\s+sold|sold)\b", re.I)
ACTIVE_WORD_RE = re.compile(r"\bactive\b", re.I)
STATUS_LABEL_RE = re.compile(r"\bstatus\s*[:：]\s*([A-Za-z][A-Za-z\- ]{0,40})", re.I)
SOLD_START_RE = re.compile(r"(?:conditionally\s+sold|sold)\b", re.I)


def image_file_words(image_url: str) -> str:
    """'.../Ref.-1492-CONDITIONALLY-SOLD-1024x628.png' -> 'Ref 1492 CONDITIONALLY SOLD 1024x628 png'"""
    name = unquote(urlparse(image_url).path.rsplit("/", 1)[-1])
    return re.sub(r"[-_.+\s]+", " ", name).strip()


def filename_says_sold(image_url: str) -> bool:
    return bool(SOLD_WORDS_RE.search(image_file_words(image_url)))


def filename_says_active(image_url: str) -> bool:
    return bool(ACTIVE_WORD_RE.search(image_file_words(image_url)))


def find_status_image(site: dict, parsed: PageParser, html: str) -> str | None:
    """The listing's status banner: the first image whose file name ends with the
    site's status_image_suffix."""
    suffix = (site.get("status_image_suffix") or "").lower()
    if not suffix:
        return None
    for img in parsed.imgs:
        if urlparse(img).path.lower().endswith(suffix):
            return img
    for match in re.finditer(r"""https?:[^\s"'<>()]*?""" + re.escape(suffix), (html or "").replace("\\/", "/"), re.I):
        return match.group(0)
    return None


def detect_skip_reason(site: dict, markdown: str, parsed: PageParser) -> str | None:
    """Reasons to drop a page without asking Gemini (None = keep it)."""
    pattern = site.get("skip_if_h1_matches")
    if pattern:
        headings = list(parsed.h1)
        if not headings:
            headings = [line[2:].strip() for line in markdown.splitlines() if line.startswith("# ")][:1]
        regex = re.compile(pattern, re.I)
        for heading in headings:
            match = regex.search(heading)
            if match:
                return f"title says '{match.group(0)}'"

    if site.get("skip_if_status_label"):
        text = parsed.text or re.sub(r"[*_`]+", "", markdown)
        match = STATUS_LABEL_RE.search(text)  # first "Status: ..." on the page
        if match and SOLD_START_RE.match(match.group(1).strip()):
            return f"Status: {match.group(1).strip()}"
    return None


# ---- Browser steps (pick a dropdown option, press a button) ------------------
# Used for practice4sale.ca, where listings only appear after choosing a province
# and pressing "Go". Runs inside crawl4ai just before it reads the page.

STEP_STATE: dict = {"installed": False, "steps": None, "baseline": None}

JS_SELECT_OPTION = """
(want) => {
  want = want.trim().toLowerCase();
  const visible = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  const found = [];
  for (const sel of document.querySelectorAll('select')) {
    const opts = [...sel.options];
    const opt = opts.find(o => o.text.trim().toLowerCase() === want)
             || opts.find(o => o.text.trim().toLowerCase().includes(want));
    if (opt) found.push([sel, opt]);
  }
  const pick = found.find(([s]) => visible(s)) || found[0];
  if (!pick) return false;
  pick[0].value = pick[1].value;
  pick[1].selected = true;
  return true;
}
"""

JS_TAG_BUTTON = """
(want) => {
  want = want.trim().toLowerCase();
  document.querySelectorAll('[data-crawl-click]').forEach(e => e.removeAttribute('data-crawl-click'));
  const labels = e => [
    e.value, e.innerText, e.textContent, e.alt, e.title,
    e.getAttribute && e.getAttribute('aria-label'),
    ...[...(e.querySelectorAll ? e.querySelectorAll('img') : [])].map(i => i.alt),
  ].filter(Boolean).map(x => String(x).trim().toLowerCase());
  const visible = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  const matches = [...document.querySelectorAll(
    'button, input[type=submit], input[type=button], input[type=image], a'
  )].filter(e => labels(e).includes(want));
  const pick = matches.find(visible) || matches[0];
  if (!pick) return false;
  pick.setAttribute('data-crawl-click', '1');
  return true;
}
"""

JS_DISPATCH_CHANGE = """
() => {
  for (const sel of document.querySelectorAll('select')) {
    sel.dispatchEvent(new Event('change', { bubbles: true }));
  }
}
"""


async def run_browser_steps(page, steps: dict) -> None:
    link = steps.get("wait_for_link") or ""
    css = f'a[href*="{link}"]' if link else None

    baseline: list[str] = []
    if css:
        baseline = await page.eval_on_selector_all(css, "els => els.map(e => e.href)")
    STEP_STATE["baseline"] = baseline

    chosen = False
    option = steps.get("select_option")
    if option:
        chosen = bool(await page.evaluate(JS_SELECT_OPTION, option))

    clicked = False
    button = steps.get("click_text")
    if button:
        tagged = bool(await page.evaluate(JS_TAG_BUTTON, button))
        if tagged:
            await page.locator("[data-crawl-click='1']").first.click(timeout=10000)
            clicked = True
        elif chosen:
            await page.evaluate(JS_DISPATCH_CHANGE)  # no button found: try the dropdown's own change event

    try:
        await page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass

    arrived = None
    if css:
        try:
            await page.wait_for_function(
                "([css, n]) => document.querySelectorAll(css).length > n",
                arg=[css, len(baseline)],
                timeout=30000,
            )
            arrived = True
        except Exception:
            arrived = False
    try:
        await page.wait_for_load_state("networkidle", timeout=10000)
    except Exception:
        pass
    after = await page.locator(css).count() if css else 0
    print(
        f"[STEPS] option '{option}' chosen={chosen}, button '{button}' clicked={clicked}, "
        f"'{link}' links before={len(baseline)} after={after}, new links appeared={arrived}"
    )


async def browser_steps_hook(page, context=None, **kwargs):
    """crawl4ai hook (runs just before the page's HTML is read)."""
    steps = STEP_STATE.get("steps")
    if steps:
        try:
            await run_browser_steps(page, steps)
        except Exception as exc:
            print(f"[STEPS] ERROR while running browser steps: {exc}")
    return page


def build_start_page_actions(steps: dict) -> tuple[list[str], str | None]:
    """Fallback if crawl4ai hooks are unavailable: the same steps as plain JavaScript
    plus a wait condition, passed through CrawlerRunConfig(js_code=..., wait_for=...).

    The wait condition is "more links containing `wait_for_link` than there were
    before we clicked anything", so links that were already on the page (for
    example another tab's listings) don't end the wait early.
    """
    option = json.dumps(steps.get("select_option", ""))
    button = json.dumps(steps.get("click_text", ""))
    link = steps.get("wait_for_link") or ""
    link_selector = json.dumps(f'a[href*="{link}"]') if link else "null"

    js = f"""
(async () => {{
  const wantOption = {option}.trim().toLowerCase();
  const wantButton = {button}.trim().toLowerCase();
  const linkSelector = {link_selector};

  try {{
    if (linkSelector) {{
      sessionStorage.setItem('__crawl_baseline', String(document.querySelectorAll(linkSelector).length));
    }}
  }} catch (e) {{}}

  const visible = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  let chosenSelect = null;
  if (wantOption) {{
    const found = [];
    for (const sel of document.querySelectorAll('select')) {{
      const opts = [...sel.options];
      const opt = opts.find(o => o.text.trim().toLowerCase() === wantOption)
               || opts.find(o => o.text.trim().toLowerCase().includes(wantOption));
      if (opt) found.push([sel, opt]);
    }}
    const pick = found.find(([s]) => visible(s)) || found[0];
    if (pick) {{ pick[0].value = pick[1].value; pick[1].selected = true; chosenSelect = pick[0]; }}
  }}

  if (wantButton) {{
    const labels = e => [
      e.value, e.innerText, e.textContent, e.alt, e.title,
      e.getAttribute && e.getAttribute('aria-label'),
      ...[...(e.querySelectorAll ? e.querySelectorAll('img') : [])].map(i => i.alt),
    ].filter(Boolean).map(x => String(x).trim().toLowerCase());
    const matches = [...document.querySelectorAll(
      'button, input[type=submit], input[type=button], input[type=image], a'
    )].filter(e => labels(e).includes(wantButton));
    const btn = matches.find(visible) || matches[0];
    if (btn) {{
      setTimeout(() => btn.click(), 100);
    }} else if (chosenSelect) {{
      chosenSelect.dispatchEvent(new Event('change', {{ bubbles: true }}));
    }}
  }}
}})();
""".strip()

    wait_for = None
    if link:
        wait_for = (
            "js:() => { let base = 0; "
            "try { base = Number(sessionStorage.getItem('__crawl_baseline')) || 0; } catch (e) {} "
            "return document.querySelectorAll(" + json.dumps(f'a[href*="{link}"]') + ").length > base; }"
        )
    return [js], wait_for


# ---- Choosing which links to follow ------------------------------------------

def should_follow(link_url: str, start_host: str, site: dict) -> bool:
    parsed = urlparse(link_url)
    if parsed.scheme not in ("http", "https"):
        return False
    if host_of(link_url) != start_host:
        return False  # stay on the same website
    lowered = link_url.lower()
    if parsed.path.lower().endswith(SKIP_EXTENSIONS):
        return False
    blocked = GLOBAL_LINK_MUST_NOT_CONTAIN + site.get("link_must_not_contain", [])
    if any(bad in lowered for bad in blocked):
        return False
    if any(re.search(rx, link_url, re.I) for rx in site.get("link_exclude_regex", [])):
        return False
    must = site.get("link_must_contain", [])
    if must and not any(good in lowered for good in must):
        return False
    return True


def links_from_rows(markdown: str, keywords: List[str]) -> List[str]:
    """Fallback: pull links only from lines of the page that mention a keyword."""
    wanted = [k.lower() for k in keywords]
    found: List[str] = []
    for line in markdown.splitlines():
        if any(k in line.lower() for k in wanted):
            found.extend(re.findall(r"\((https?://[^)\s]+)\)", line))
    return found


def candidate_links(result, site: dict, parsed: PageParser, markdown: str) -> List[str]:
    """Links on a crawled page that we might follow (in page order, no repeats)."""
    wanted_cell = (site.get("row_cell_equals") or "").strip().lower()
    if wanted_cell:
        if parsed.rows:
            hrefs: List[str] = []
            for cells, row_hrefs in parsed.rows:
                if any(c.strip().lower() == wanted_cell for c in cells):
                    hrefs.extend(row_hrefs)
            return list(dict.fromkeys(hrefs))
        return list(dict.fromkeys(links_from_rows(markdown, [wanted_cell])))

    hrefs = []
    for link in (getattr(result, "links", None) or {}).get("internal", []):
        href = link.get("href") if isinstance(link, dict) else None
        if href:
            hrefs.append(href)
    hrefs.extend(href for href, _imgs in parsed.anchors)
    return list(dict.fromkeys(hrefs))


# ---- The crawl ---------------------------------------------------------------

async def crawl_site(
    crawler: AsyncWebCrawler,
    site: dict,
    run_cfg: CrawlerRunConfig,
    start_cfg: CrawlerRunConfig | None = None,
) -> dict[str, dict]:
    """Breadth-first crawl: start page, then its links, then their links, etc.

    Returns {url: {"content", "site", "skip_reason", "status_image"}} for the pages
    that should be evaluated.
    """
    start_url = normalize_url(site["url"])
    start_host = host_of(start_url)
    max_depth = site.get("max_depth", DEFAULT_MAX_DEPTH)
    max_pages = site.get("max_pages", DEFAULT_MAX_PAGES)
    eval_regex = re.compile(site["evaluate_url_regex"], re.I) if site.get("evaluate_url_regex") else None
    evaluate_start = site.get("evaluate_start_page", True)

    pages: dict[str, dict] = {}
    crawled = 0
    seen: set[str] = {start_url}
    blocked: set[str] = set()  # listings already known to be sold (from a status image)
    queue: deque[tuple[str, int]] = deque([(start_url, 0)])

    while queue and crawled < max_pages:
        url, depth = queue.popleft()
        if depth > 0 and url in blocked:
            continue

        steps = site.get("browser_steps") if depth == 0 else None
        STEP_STATE["steps"] = steps if (steps and STEP_STATE["installed"]) else None
        STEP_STATE["baseline"] = None
        try:
            # Browser steps (dropdown + button) apply to the start page only.
            if depth == 0 and start_cfg and not STEP_STATE["steps"]:
                cfg = start_cfg  # hook not available: use the JavaScript version of the steps
            else:
                cfg = run_cfg
            result = await crawler.arun(url=url, config=cfg)

            if steps and STEP_STATE["steps"] and STEP_STATE["baseline"] is None and start_cfg:
                # The hook was installed but never ran: redo the start page with the JS version.
                print(f"[WARN] {start_host}: browser-steps hook did not run; retrying with the JavaScript version.")
                STEP_STATE["steps"] = None
                result = await crawler.arun(url=url, config=start_cfg)
        except Exception as exc:
            print(f"[ERROR] Exception crawling {url}: {exc}")
            continue
        finally:
            STEP_STATE["steps"] = None

        if not (result.success and result.markdown):
            print(f"[WARN] Failed to crawl {url}: {result.error_message}")
            continue

        crawled += 1
        print(f"[CRAWL] depth={depth} {url}")
        markdown = str(result.markdown)
        html = getattr(result, "html", "") or ""
        parsed = parse_page(html, url)

        # Listing cards whose status image says Sold / Conditionally Sold: don't open them.
        if site.get("status_image_suffix"):
            suffix = site["status_image_suffix"].lower()
            for href, imgs in parsed.anchors:
                for img in imgs:
                    if urlparse(img).path.lower().endswith(suffix) and filename_says_sold(img):
                        blocked.add(normalize_url(href))

        should_evaluate = bool(eval_regex.search(url)) if eval_regex else (depth > 0 or evaluate_start)
        if should_evaluate:
            pages[url] = {
                "content": markdown[:25000],
                "site": site,
                "skip_reason": detect_skip_reason(site, markdown, parsed),
                "status_image": find_status_image(site, parsed, html),
            }

        if depth >= max_depth:
            continue

        # Links that were already on the page before the browser steps ran belong to
        # something else (for example another tab's listings), so leave them out.
        already_there = {normalize_url(u) for u in (STEP_STATE["baseline"] or [])} if depth == 0 else set()

        queued = 0
        for href in candidate_links(result, site, parsed, markdown):
            href = normalize_url(href)
            if href in seen or href in blocked or href in already_there:
                continue
            if not should_follow(href, start_host, site):
                continue
            seen.add(href)
            queue.append((href, depth + 1))
            queued += 1
        if depth == 0:
            print(f"[CRAWL] {start_host}: start page gave {queued} link(s) to follow.")

    print(f"[CRAWL] {start_host}: crawled {crawled} page(s), {len(pages)} to evaluate.")
    if crawled > 1 and eval_regex and not pages:
        print(f"[WARN] {start_host}: no crawled page matched evaluate_url_regex "
              f"{site['evaluate_url_regex']!r}; check that pattern.")
    return pages


async def fetch_pages(sites: List[dict]) -> dict[str, dict]:
    browser_cfg = BrowserConfig(headless=True, verbose=False)
    cfg_kwargs = dict(
        cache_mode=CacheMode.BYPASS,
        word_count_threshold=1,  # keep short lines such as "Status: Sold"
        delay_before_return_html=2.0,  # give JS-rendered listings time to load
    )
    if RESPECT_ROBOTS_TXT:
        cfg_kwargs["check_robots_txt"] = True
    run_cfg = CrawlerRunConfig(**cfg_kwargs)

    pages: dict[str, dict] = {}
    async with AsyncWebCrawler(config=browser_cfg) as crawler:
        STEP_STATE["installed"] = False
        try:
            crawler.crawler_strategy.set_hook("before_retrieve_html", browser_steps_hook)
            STEP_STATE["installed"] = True
        except Exception as exc:
            print(f"[WARN] Could not install the browser-steps hook ({exc}); using the JavaScript fallback.")

        for site in sites:
            start_cfg = None
            if site.get("browser_steps"):
                js_code, wait_for = build_start_page_actions(site["browser_steps"])
                start_kwargs = dict(cfg_kwargs, js_code=js_code)
                if wait_for:
                    start_kwargs["wait_for"] = wait_for
                start_cfg = CrawlerRunConfig(**start_kwargs)
            elif site.get("wait_for_css"):
                start_cfg = CrawlerRunConfig(**dict(cfg_kwargs, wait_for=f"css:{site['wait_for_css']}"))
            try:
                pages.update(await crawl_site(crawler, site, run_cfg, start_cfg))
            except Exception as exc:
                # One broken site shouldn't stop the others.
                print(f"[ERROR] Site failed {site['url']}: {exc}")

    return pages


def evaluate_page_with_gemini(
    client: genai.Client, url: str, markdown_text: str, criteria: str = CRITERIA
) -> PageEvaluation:
    prompt = f"""
You are a strict data filter. Evaluate the webpage content below against the user's criteria.
The page may be a listings index or a single listing's detail page.
Only set has_match=true if there is concrete evidence in the content matching the criteria.

CRITERIA:
{criteria}

SOURCE URL:
{url}

WEBPAGE MARKDOWN:
{markdown_text}
""".strip()

    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=PageEvaluation,
            temperature=0.1,
        ),
    )

    if response.parsed and isinstance(response.parsed, PageEvaluation):
        return response.parsed
    return PageEvaluation.model_validate_json(response.text)


# ---- Memory of listings already checked/alerted ------------------------------
# The GitHub workflow commits this file back to the repo after each run, so the
# next run knows which listing pages it has already told you about.
SEEN_FILE = Path(__file__).resolve().parent / "seen_listings.json"

# A page that did NOT match is looked at again after this many days (in case the
# listing was updated). A page you were already alerted about is never re-alerted.
RECHECK_NON_MATCH_DAYS = 14

# Forget pages that haven't appeared on any crawl for this long (sold/removed).
FORGET_AFTER_DAYS = 60


def load_seen() -> dict:
    try:
        data = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:
        print(f"[WARN] Could not read {SEEN_FILE.name} ({exc}); starting fresh.")
        return {}
    pages = data.get("pages", {}) if isinstance(data, dict) else {}
    return pages if isinstance(pages, dict) else {}


def save_seen(pages: dict) -> None:
    SEEN_FILE.write_text(
        json.dumps({"pages": pages}, indent=1, sort_keys=True), encoding="utf-8"
    )


def _days_ago(iso_date: str | None, today: date) -> int | None:
    try:
        return (today - date.fromisoformat(iso_date)).days
    except Exception:
        return None


def needs_evaluation(entry: dict | None, today: date, fingerprint: str | None = None) -> bool:
    if not entry:
        return True  # never seen
    if entry.get("alerted"):
        return False  # already told you; never again
    if entry.get("pending"):
        return True  # matched earlier but the alert wasn't sent yet
    if fingerprint is not None and entry.get("criteria") != fingerprint:
        return True  # checked under different criteria (they were edited): check again
    age = _days_ago(entry.get("last_checked"), today)
    return age is None or age >= RECHECK_NON_MATCH_DAYS


def prune_seen(seen: dict, today: date) -> dict:
    kept = {}
    for url, entry in seen.items():
        age = _days_ago(entry.get("last_seen") or entry.get("last_checked"), today)
        if age is None or age <= FORGET_AFTER_DAYS:
            kept[url] = entry
    return kept
# ------------------------------------------------------------------------------


MAX_ALERTS_PER_RUN = 15  # safety cap on how many notifications one run can send


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text).split())  # collapse newlines/extra spaces
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _ascii(text: str) -> str:
    # HTTP headers can't carry most non-Latin characters; strip them from headers only.
    return text.encode("ascii", "ignore").decode("ascii").strip()


def alert_body(url: str, evaluation: PageEvaluation, info: dict) -> str:
    """Short phone notification: title, key numbers, top red flags, link."""
    data = info.get(url) or {}
    details = data.get("details")
    first = evaluation.matches[0]
    lines = [_clip(first.title, 100)]
    lines.append(facts_line(details, data.get("score")) or _clip(first.details, 250))
    flags = (_g(details, "red_flags") or [])[:2]
    if flags:
        lines.append("Flags: " + "; ".join(_clip(f, 70) for f in flags))
    for item in evaluation.matches[1:3]:  # a page that lists several clinics
        lines += ["", _clip(item.title, 100), _clip(item.details, 250)]
    lines += ["", url]
    return "\n".join(lines).strip()


def send_ntfy_alert(findings: list[tuple[str, PageEvaluation]], info: dict | None = None) -> list[str]:
    """Send one short notification per matching page (best score first), so none get cut off.

    Tapping a notification opens that page (via the Click header).
    Returns the URLs that were actually sent, so only those are marked as seen.
    """
    info = info or {}
    topic = os.environ["NTFY_TOPIC"]
    to_send = _ranked(findings, info)[:MAX_ALERTS_PER_RUN]
    sent: list[str] = []

    for url, evaluation in to_send:
        body = alert_body(url, evaluation, info)
        title = _ascii(_clip(evaluation.matches[0].title, 80)) or "Dental practice match"

        try:
            resp = requests.post(
                f"https://ntfy.sh/{topic}",
                data=body.encode("utf-8"),
                headers={
                    "Title": title,
                    "Click": url,
                    "Priority": "default",
                    "Tags": "mag",
                },
                timeout=15,
            )
            resp.raise_for_status()
            sent.append(url)
        except Exception as exc:
            print(f"[ERROR] ntfy send failed for {url}: {exc}")
        time.sleep(1)

    extra = len(findings) - len(to_send)
    if extra > 0:
        try:
            requests.post(
                f"https://ntfy.sh/{topic}",
                data=f"{extra} more matching page(s) will be sent in the next run.".encode("utf-8"),
                headers={"Title": "More matches queued", "Tags": "mag"},
                timeout=15,
            ).raise_for_status()
        except Exception as exc:
            print(f"[ERROR] ntfy overflow notice failed: {exc}")

    return sent


def _with_retry(label: str, fn):
    """Run fn(); on failure wait and try once more. Returns None if both attempts fail."""
    for attempt in (1, 2):
        try:
            return fn()
        except Exception as exc:
            print(f"[ERROR] {label}: attempt {attempt} failed: {exc}")
            if attempt == 1:
                time.sleep(GEMINI_RETRY_WAIT_SECONDS)
    return None


def evaluate_with_retry(
    client: genai.Client, url: str, content: str, criteria: str = CRITERIA
) -> PageEvaluation | None:
    """Evaluate one page; retry once after a pause (rate limits), else give up on it."""
    return _with_retry(
        f"Gemini evaluation of {url}",
        lambda: evaluate_page_with_gemini(client, url, content, criteria),
    )


def _read_status_image(client: genai.Client, image_url: str) -> bool:
    """Download a listing's status banner and ask Gemini what it says.
    True = Sold or Conditionally Sold, False = anything else."""
    resp = requests.get(image_url, timeout=25, headers={"User-Agent": "Mozilla/5.0"})
    resp.raise_for_status()
    data = resp.content
    if not data or len(data) > 8_000_000:
        raise RuntimeError(f"unusable image size ({len(data)} bytes)")
    mime = (resp.headers.get("Content-Type") or "image/png").split(";")[0].strip()
    if not mime.startswith("image/"):
        mime = "image/png"

    prompt = (
        "This image is the photo/banner of a dental practice listing. It shows the listing's status, "
        "which is one of: Active, Conditionally Sold, Sold. Report only what the image literally says. "
        "Answer with status = active, conditionally_sold, sold, or unknown (if no status is visible)."
    )
    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=[types.Part.from_bytes(data=data, mime_type=mime), prompt],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ImageStatus,
            temperature=0.0,
        ),
    )
    result = response.parsed if isinstance(response.parsed, ImageStatus) else ImageStatus.model_validate_json(response.text)
    status = result.status.strip().lower().replace(" ", "_").replace("-", "_")
    print(f"[STATUS] image says '{status}': {image_url}")
    return status in ("sold", "conditionally_sold")


def status_image_says_sold(client: genai.Client, image_url: str) -> bool | None:
    """True/False, or None if the image couldn't be read (then the page is retried next run)."""
    return _with_retry(f"reading status image {image_url}", lambda: _read_status_image(client, image_url))


def record_checked(seen: dict, url: str, today_iso: str, matched: bool, fingerprint: str | None = None) -> dict:
    entry = seen.setdefault(url, {"first_seen": today_iso, "alerted": False})
    entry["last_seen"] = today_iso
    entry["last_checked"] = today_iso
    if fingerprint is not None:
        entry["criteria"] = fingerprint  # which criteria this page was checked against
    entry["pending"] = bool(matched)  # True until the alert is really sent
    return entry


# ---- Listing details, ranking, due-diligence questions, running spreadsheet ---
# For every listing that passes the criteria, Gemini reads the page a second time and
# pulls out the key facts (price, revenue, operatories...) plus red flags and questions
# to ask the broker. The numbers feed a rough score used to sort the list, and every
# clinic is kept in a spreadsheet (clinics.csv) that is saved back to the repo.

DUE_DILIGENCE_TOPICS = """
- Financials: collections vs production, three-year trend, overhead, owner's take-home pay, accounts
  receivable, and exactly what the price includes (assets or shares, equipment, supplies, records)
- Patients: active patient count, new patients per month, recall/hygiene schedule, patient attrition,
  how many patients are tied to the selling dentist, insurance / CDCP / fee-guide mix
- Team and transition: associate dentists' agreements, staff tenure and wages, whether the seller will
  stay on and for how long, non-compete terms
- Premises: lease time remaining, renewal options, landlord consent to assign, rent, whether the building
  is for sale
- Equipment and technology: age and condition of chairs, x-ray, sterilization; practice-management
  software; who owns the patient records
- Compliance and legal: RCDSO inspection history, claims or disputes, licences
- The sale itself: why the owner is selling, how long it has been listed, other offers or interest
"""


class ListingDetails(BaseModel):
    city: Optional[str] = Field(description="City or town of the practice, if stated")
    asking_price: Optional[int] = Field(
        description="Asking price for the practice in CAD, whole dollars, only if stated"
    )
    annual_revenue: Optional[int] = Field(
        description="Annual gross revenue or collections in CAD, whole dollars, only if stated"
    )
    operatories: Optional[int] = Field(description="Number of operatories as stated")
    operatories_text: Optional[str] = Field(
        description="The wording used for operatories, e.g. '3 equipped + 1 plumbed'"
    )
    patient_count: Optional[int] = Field(description="Active patients, if stated")
    real_estate_included: Optional[bool] = Field(
        description="True if the building is included or for sale with the practice, False if clearly leased, "
        "null if not stated",
    )
    lease_info: Optional[str] = Field(description="Lease terms or time remaining, if stated")
    reason_for_sale: Optional[str] = Field(description="Why the owner is selling, if stated")
    equipment_notes: Optional[str] = Field(description="Equipment, technology and software mentioned")
    hours_notes: Optional[str] = Field(description="Days or hours open, if stated")
    summary: str = Field(description="One or two plain sentences describing the practice")
    red_flags: List[str] = Field(description="Up to 5 short concerns or notable missing facts")
    broker_questions: List[str] = Field(
        description="5 to 8 specific questions to ask the broker or seller"
    )


def _g(details, name: str):
    return getattr(details, name, None) if details is not None else None


def analyze_listing_with_gemini(client: genai.Client, url: str, markdown_text: str) -> ListingDetails:
    prompt = f"""
You are helping a buyer evaluate a dental practice listing in Ontario, Canada.
Use ONLY facts stated on the page below. Never guess, estimate or invent anything.
If a fact is not stated, leave that field empty (null).

Field rules:
- Money is in Canadian dollars, as whole numbers with no symbols or commas.
- asking_price is the price asked for the practice, NOT its revenue.
- annual_revenue is annual gross revenue or collections. If only a monthly figure is stated, multiply it by 12.
- operatories is the number stated. For wording like "3 equipped + 1 plumbed" give 3 and put the wording in operatories_text.
- red_flags: at most 5 short items (under 100 characters each): real concerns visible in the listing,
  or important facts the listing does not state.
- broker_questions: 5 to 8 specific questions (under 140 characters each) the buyer should ask, focused on what
  the page does NOT answer or on anything risky. Choose from these topics where they are relevant:
{DUE_DILIGENCE_TOPICS}

SOURCE URL:
{url}

WEBPAGE MARKDOWN:
{markdown_text}
""".strip()

    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ListingDetails,
            temperature=0.1,
        ),
    )
    if response.parsed and isinstance(response.parsed, ListingDetails):
        return response.parsed
    return ListingDetails.model_validate_json(response.text)


def analyze_with_retry(client: genai.Client, url: str, content: str) -> ListingDetails | None:
    return _with_retry(f"Gemini listing analysis of {url}", lambda: analyze_listing_with_gemini(client, url, content))


# ---- Ranking: a rough sorting aid, NOT a valuation. Edit these numbers to taste. ----
SCORE_PRICE_POINTS = 40        # lower asking price relative to revenue scores higher
SCORE_OPERATORY_POINTS = 30    # more operatories (4 or more) scores higher
SCORE_COMPLETENESS_POINTS = 30 # listings that state more of the key facts score higher
PRICE_RATIO_BEST = 0.50        # asking price / annual revenue at or below this = full price points
PRICE_RATIO_WORST = 1.00       # at or above this = zero price points


def price_to_revenue(details) -> float | None:
    price, revenue = _g(details, "asking_price"), _g(details, "annual_revenue")
    try:
        if price and revenue and price > 0 and revenue > 0:
            ratio = price / revenue
            if 0.05 <= ratio <= 5:  # outside this range the figures were probably misread
                return round(ratio, 2)
    except TypeError:
        pass
    return None


def score_listing(details) -> int:
    """0-100. Price vs revenue, operatory count, and how much of the key information is stated."""
    if details is None:
        return 0
    points = 0.0
    ratio = price_to_revenue(details)
    if ratio is not None:
        span = PRICE_RATIO_WORST - PRICE_RATIO_BEST
        points += SCORE_PRICE_POINTS * min(1.0, max(0.0, (PRICE_RATIO_WORST - ratio) / span))
    ops = _g(details, "operatories")
    if isinstance(ops, int) and ops >= 4:
        points += min(SCORE_OPERATORY_POINTS, 12 + (ops - 4) * 6)
    key_fields = ["asking_price", "annual_revenue", "operatories", "patient_count",
                  "real_estate_included", "lease_info", "reason_for_sale", "equipment_notes"]
    known = sum(1 for name in key_fields if _g(details, name) not in (None, ""))
    points += SCORE_COMPLETENESS_POINTS * known / len(key_fields)
    return int(round(points))


def _money(value) -> str:
    return f"${int(value):,}"


def facts_line(details, score: int | None = None, sep: str = " | ") -> str:
    """'Toronto | Ask $699,000 | Rev $730,000 | 5 ops | price/rev 0.96 | score 72'"""
    if details is None:
        return ""
    parts = []
    if _g(details, "city"):
        parts.append(str(_g(details, "city")))
    if _g(details, "asking_price"):
        parts.append(f"Ask {_money(_g(details, 'asking_price'))}")
    if _g(details, "annual_revenue"):
        parts.append(f"Rev {_money(_g(details, 'annual_revenue'))}")
    if _g(details, "operatories"):
        parts.append(f"{_g(details, 'operatories')} ops")
    ratio = price_to_revenue(details)
    if ratio is not None:
        parts.append(f"price/rev {ratio}")
    if score is not None:
        parts.append(f"score {score}/100")
    return sep.join(parts)


# ---- The running spreadsheet (clinics.csv) ----
LISTINGS_FILE = Path(__file__).resolve().parent / "clinics.csv"
CSV_COLUMNS = [
    "status", "score", "first_seen", "last_seen", "site", "title", "city", "asking_price",
    "annual_revenue", "price_to_revenue", "operatories", "operatories_text", "patients",
    "real_estate_included", "lease", "reason_for_sale", "equipment", "hours", "summary",
    "red_flags", "broker_questions", "url",
]


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


class ClinicBook:
    """One row per clinic that met the criteria, kept between runs in clinics.csv."""

    def __init__(self, path: Path):
        self.path = path
        self.rows: dict[str, dict] = {}
        self.touched: set[str] = set()
        try:
            with open(path, newline="", encoding="utf-8-sig") as fh:
                for row in csv.DictReader(fh):
                    url = (row.get("url") or "").strip()
                    if url:
                        self.rows[url] = {c: row.get(c) or "" for c in CSV_COLUMNS}
        except FileNotFoundError:
            pass
        except Exception as exc:
            print(f"[WARN] Could not read {path.name} ({exc}); starting a new spreadsheet.")

    def touch(self, url: str, today_iso: str) -> None:
        row = self.rows.get(url)
        if row is not None:
            row["last_seen"] = today_iso
            row["status"] = "Active"
            self.touched.add(url)

    def mark_sold(self, url: str, reason: str, today_iso: str) -> None:
        row = self.rows.get(url)
        if row is not None:
            row["last_seen"] = today_iso
            row["status"] = f"Sold / under offer: {_clip(reason, 60)} ({today_iso})"
            self.touched.add(url)

    def upsert(self, url: str, site: str, title: str, details, score, today_iso: str) -> None:
        row = self.rows.setdefault(url, {c: "" for c in CSV_COLUMNS})
        row["url"] = url
        row["site"] = site
        row["title"] = _clip(title, 160)
        row["first_seen"] = row["first_seen"] or today_iso
        row["last_seen"] = today_iso
        row["status"] = "Active"
        if details is not None:  # if the analysis failed, keep whatever was known before
            row.update({
                "score": _cell(score),
                "city": _cell(_g(details, "city")),
                "asking_price": _cell(_g(details, "asking_price")),
                "annual_revenue": _cell(_g(details, "annual_revenue")),
                "price_to_revenue": _cell(price_to_revenue(details)),
                "operatories": _cell(_g(details, "operatories")),
                "operatories_text": _cell(_g(details, "operatories_text")),
                "patients": _cell(_g(details, "patient_count")),
                "real_estate_included": _cell(_g(details, "real_estate_included")),
                "lease": _cell(_g(details, "lease_info")),
                "reason_for_sale": _cell(_g(details, "reason_for_sale")),
                "equipment": _cell(_g(details, "equipment_notes")),
                "hours": _cell(_g(details, "hours_notes")),
                "summary": _cell(_g(details, "summary")),
                "red_flags": " | ".join(_g(details, "red_flags") or []),
                "broker_questions": " | ".join(_g(details, "broker_questions") or []),
            })
        self.touched.add(url)

    def finalize(self, crawled_sites: set[str]) -> None:
        """A clinic that was not found this time, on a site that WAS crawled, is flagged."""
        for url, row in self.rows.items():
            if url not in self.touched and row.get("status", "").startswith("Active") \
                    and row.get("site") in crawled_sites:
                row["status"] = "Not seen on latest run"

    def save(self) -> None:
        if not self.rows and not self.path.exists():
            return

        def order(row: dict):
            try:
                score = int(float(row.get("score") or 0))
            except ValueError:
                score = 0
            return (0 if row.get("status") == "Active" else 1, -score, row.get("first_seen", ""))

        with open(self.path, "w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
            writer.writeheader()
            for row in sorted(self.rows.values(), key=order):
                writer.writerow(row)


def _ranked(findings: list, info: dict) -> list:
    """Best score first (listings without details last)."""
    return sorted(findings, key=lambda f: (-((info.get(f[0]) or {}).get("score") or 0), host_of(f[0]), f[0]))


def _md(text: str) -> str:
    """Escape characters that would break a Markdown line."""
    return re.sub(r"([\\`*_{}\[\]<>#|])", r"\\\1", text)


def write_listing_report(findings: list, info: dict, failed: int, heading: str, intro: str) -> None:
    """Full write-up of each clinic on the run's Summary page in GitHub Actions."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [f"# {heading} ({date.today().isoformat()})", "", intro, ""]
    for i, (url, evaluation) in enumerate(_ranked(findings, info), 1):
        data = info.get(url) or {}
        details = data.get("details")
        first = evaluation.matches[0]
        score = f" — score {data['score']}/100" if data.get("score") is not None else ""
        lines.append(f"### {i}. {_md(_clip(first.title, 100))}{score}")
        facts = facts_line(details, None, sep=" · ") or _clip(first.details, 250)
        if facts:
            lines.append(_md(facts))
        if _g(details, "summary"):
            lines += ["", _md(_g(details, "summary"))]
        flags = _g(details, "red_flags") or []
        if flags:
            lines += ["", "**Red flags:** " + _md("; ".join(flags))]
        questions = _g(details, "broker_questions") or []
        if questions:
            lines += ["", "**Ask the broker:**"]
            lines += [f"{n}. {_md(q)}" for n, q in enumerate(questions, 1)]
        lines += ["", f"[open listing]({url})", ""]
    if failed:
        lines += ["", f"_{failed} page(s) could not be checked this time._"]
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def send_ntfy_list(header: str, entries: list[tuple[str, str, str]], warning: str = "") -> bool:
    """Send the daily report as a few notifications, each small enough not to be cut off.
    Returns True only if every notification was sent."""
    topic = os.environ["NTFY_TOPIC"]
    blocks = [header]
    if warning:
        blocks.append(warning)
    blocks.append(f"All clinics currently for sale: {len(entries)}")
    blocks += [f"{i}. {title}\n{details}\n{url}" for i, (title, details, url) in enumerate(entries, 1)]

    chunks: list[list[str]] = []
    current: list[str] = []
    size = 0
    for block in blocks:
        n = len(block.encode("utf-8")) + 2
        if current and size + n > 3300:
            chunks.append(current)
            current, size = [], 0
        current.append(block)
        size += n
    chunks.append(current)

    all_sent = True
    for k, chunk in enumerate(chunks, 1):
        title = f"Daily clinic report ({k}/{len(chunks)})" if len(chunks) > 1 else "Daily clinic report"
        try:
            requests.post(
                f"https://ntfy.sh/{topic}",
                data="\n\n".join(chunk).encode("utf-8"),
                headers={"Title": title, "Priority": "default", "Tags": "clipboard"},
                timeout=15,
            ).raise_for_status()
        except Exception as exc:
            all_sent = False
            print(f"[ERROR] ntfy report notification {k}/{len(chunks)} failed: {exc}")
        time.sleep(1)
    return all_sent


def available_entries(book: ClinicBook, new_urls: set[str]) -> list[tuple[str, str, str]]:
    """Every clinic marked Active in the spreadsheet: new ones first, then best score."""
    def score(row: dict) -> int:
        try:
            return int(float(row.get("score") or 0))
        except ValueError:
            return 0

    rows = [r for r in book.rows.values() if r.get("status") == "Active"]
    rows.sort(key=lambda r: (r["url"] not in new_urls, -score(r), r.get("first_seen", "")))
    entries = []
    for row in rows:
        facts = [row.get("city", "")]
        for key, label in (("asking_price", "Ask $"), ("annual_revenue", "Rev $")):
            if row.get(key, "").isdigit():
                facts.append(f"{label}{int(row[key]):,}")
        if row.get("operatories"):
            facts.append(f"{row['operatories']} ops")
        if row.get("score"):
            facts.append(f"score {row['score']}/100")
        title = ("NEW: " if row["url"] in new_urls else "") + row.get("title", "")
        entries.append((title, " | ".join(f for f in facts if f) or row.get("site", ""), row["url"]))
    return entries


async def main() -> None:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY environment variable.")

    # Show-all mode = a reset. It wipes the seen-listings memory, re-checks every page as if
    # this were the first run, lists every clinic that is currently available, and then
    # rebuilds the memory (the clinics just listed count as already shown, so only NEW
    # listings alert afterwards). Turn it on with the workflow's "show_all" option
    # (or run `python monitor.py --all`). The spreadsheet (clinics.csv) is kept and updated,
    # not wiped, so its "first seen" dates survive.
    show_all = os.environ.get("SHOW_ALL", "").strip().lower() in ("1", "true", "yes") or "--all" in sys.argv[1:]

    client = genai.Client(api_key=api_key)
    today = date.today()
    today_iso = today.isoformat()

    if show_all:
        seen: dict = {}
        print("[ALL] Show-all mode: the seen-listings memory is cleared and rebuilt from scratch, "
              "as if this were the first run.")
    else:
        seen = load_seen()
        print(f"[MEMORY] {len(seen)} page(s) remembered from earlier runs.")

    book = ClinicBook(LISTINGS_FILE)
    info: dict[str, dict] = {}  # url -> {"details": ListingDetails | None, "score": int | None}
    pages: dict = {}

    try:
        pages = await fetch_pages(SITES)

        # Note which remembered pages are still on the sites (for pruning later).
        for url in pages:
            if url in seen:
                seen[url]["last_seen"] = today_iso

        findings: list[tuple[str, PageEvaluation]] = []
        skipped_known = 0
        skipped_sold = 0
        evaluated = 0
        failed = 0
        for url, page in pages.items():
            criteria = criteria_for(page["site"])
            fingerprint = criteria_fingerprint(criteria)
            entry = seen.get(url)
            # Clinics you were already told about are re-checked every run, so the
            # daily list stays accurate (sold ones drop off).
            known = bool(entry and entry.get("alerted"))
            if not known and not needs_evaluation(entry, today, fingerprint):
                skipped_known += 1
                continue

            # 1) Is the listing sold / conditionally sold / signed LOI? (no Gemini text call needed)
            reason = page.get("skip_reason")
            image_url = page.get("status_image")
            if not reason and image_url:
                if filename_says_sold(image_url):
                    reason = f"status image file name says sold ({image_file_words(image_url)})"
                elif not filename_says_active(image_url):
                    sold = status_image_says_sold(client, image_url)
                    time.sleep(GEMINI_DELAY_SECONDS)
                    if sold is None:
                        if known:
                            book.touch(url, today_iso)  # keep it listed until it can be checked
                        failed += 1
                        print(f"[WARN] Could not read the status image for {url}; it will be retried next run.")
                        continue
                    if sold:
                        reason = "status image says Sold or Conditionally Sold"
            if reason:
                print(f"[SKIP] {url}: {reason}")
                if not known:
                    record_checked(seen, url, today_iso, matched=False, fingerprint=fingerprint)
                if url in book.rows:
                    book.mark_sold(url, reason, today_iso)
                skipped_sold += 1
                continue

            # 2) Does it meet the criteria?
            evaluation = evaluate_with_retry(client, url, page["content"], criteria)
            time.sleep(GEMINI_DELAY_SECONDS)
            if evaluation is None:
                if known:
                    book.touch(url, today_iso)  # keep it listed until it can be checked
                failed += 1
                continue  # failed twice: leave it unrecorded so tomorrow retries it
            evaluated += 1
            matched = bool(evaluation.has_match and evaluation.matches)
            if known:
                if not matched:
                    if url in book.rows:
                        book.rows[url]["status"] = f"No longer matches ({today_iso})"
                        book.touched.add(url)
                    continue
                if url in book.rows:
                    book.touch(url, today_iso)
                    continue
                # reported before but missing from the spreadsheet: add it (no new alert)
                details = analyze_with_retry(client, url, page["content"])
                time.sleep(GEMINI_DELAY_SECONDS)
                score = score_listing(details) if details is not None else None
                book.upsert(url, host_of(page["site"]["url"]), evaluation.matches[0].title,
                            details, score, today_iso)
                continue
            record_checked(seen, url, today_iso, matched=matched, fingerprint=fingerprint)
            if matched:
                # 3) Pull out the key facts, red flags and broker questions; rank; add to the spreadsheet.
                details = analyze_with_retry(client, url, page["content"])
                time.sleep(GEMINI_DELAY_SECONDS)
                score = score_listing(details) if details is not None else None
                info[url] = {"details": details, "score": score}
                book.upsert(url, host_of(page["site"]["url"]), evaluation.matches[0].title,
                            details, score, today_iso)
                findings.append((url, evaluation))

        crawled_sites = {host_of(p["site"]["url"]) for p in pages.values()}
        book.finalize(crawled_sites)

        warnings = []
        missing = [host_of(site["url"]) for site in SITES if host_of(site["url"]) not in crawled_sites]
        if missing:
            warnings.append("WARNING: no listings could be read from " + ", ".join(missing))
        if failed:
            warnings.append(f"WARNING: {failed} page(s) could not be checked.")

        new_urls = {url for url, _evaluation in findings}
        if show_all:
            header = f"Full reset: {len(findings)} clinic(s) found."
            write_listing_report(
                findings, info, failed, "Available clinics",
                f"{len(findings)} listing(s) currently meet your criteria, best score first.",
            )
        elif findings:
            header = f"{len(findings)} new clinic(s) for sale today."
            sent = send_ntfy_alert(findings, info)
            for url in sent:
                seen[url]["alerted"] = True
                seen[url]["pending"] = False
            print(f"Sent alerts for {len(sent)} of {len(findings)} matching page(s).")
            write_listing_report(
                [f for f in findings if f[0] in sent], info, 0, "New clinics",
                f"{len(sent)} new clinic(s) found, best score first.",
            )
        else:
            header = "No other clinics for sale today (nothing new)."

        # Sent on EVERY run, so a missing report means something is wrong.
        entries = available_entries(book, new_urls)
        print(f"[REPORT] {header} {len(entries)} clinic(s) currently for sale.")
        if not send_ntfy_list(header, entries, "\n".join(warnings)):
            raise RuntimeError("The daily report could not be sent to ntfy.")
        if show_all:  # the whole list reached your phone: these clinics count as already shown
            for url in new_urls:
                seen[url]["alerted"] = True
                seen[url]["pending"] = False

        print(f"[MEMORY] Skipped {skipped_known} already-handled page(s) and {skipped_sold} sold/LOI page(s); "
              f"evaluated {evaluated}.")
    finally:
        book.finalize({host_of(p["site"]["url"]) for p in pages.values()})
        book.save()
        print(f"[SHEET] Saved {LISTINGS_FILE.name} ({len(book.rows)} clinic(s)).")
        save_seen(prune_seen(seen, today))
        print(f"[MEMORY] Saved {SEEN_FILE.name}.")


if __name__ == "__main__":
    asyncio.run(main())
