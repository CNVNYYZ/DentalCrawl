import asyncio
import json
import os
import re
import time
from collections import deque
from datetime import date, timedelta
from pathlib import Path
from typing import List
from urllib.parse import urldefrag, urlparse

import requests
from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

# ---- Sites to monitor --------------------------------------------------------
# Each site can have its own settings. Only "url" is required.
#
#   url                    page to start from
#   link_must_contain      only follow links whose URL contains one of these
#                          strings ([] = follow every same-site link)
#   link_must_not_contain  never follow links containing these strings
#   max_depth              clicks deep from the start page (default 2)
#   max_pages              cap on pages crawled for this site (default 30)
#   evaluate_start_page    send the start page itself to Gemini (default True)
#   browser_steps          things to do on the START page before reading it, e.g.
#                          {"select_option": "Ontario", "click_text": "Go",
#                           "wait_for_link": "detail.aspx"}
#                          (pick a dropdown choice, click a button by its text,
#                          then wait until MORE links containing that text appear
#                          than were on the page before the click)
#   row_keywords           only follow links found on lines of the page that
#                          contain one of these words (used for job-board style
#                          tables where most rows are not practices for sale)
SITES: List[dict] = [
    {
        "url": "https://www.ppsales.com/listings/?jsf=epro-posts&tax=province:9",
        "link_must_contain": ["/listings/"],
        "max_pages": 40,
    },
    {
        "url": "https://tierthree.ca/listings/?filters=%5B%5B%22practice-type%22%2C%2217360%22%5D%2C%5B%22province%22%2C%2217359%22%5D%5D",
        "link_must_contain": ["/listings/"],
        "link_must_not_contain": ["/fr/"],  # skip the French duplicate pages
        "max_pages": 40,
    },
    {
        "url": "https://roicorp.com/practices-for-sale/dental/?listing_practice_type=0&listing_location=103",
        "link_must_contain": ["/practices-for-sale/"],  # unverified guess
        "max_pages": 30,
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
        "browser_steps": {
            "select_option": "Ontario",   # dropdown choice
            "click_text": "Go",           # button to press afterwards
            "wait_for_link": "detail.aspx",  # wait until new detail links appear (not the chiropractic ones already there)
        },
        "max_depth": 1,  # start page (after Go) -> detail pages
        "max_pages": 30,
    },
    {
        "url": "https://practiceops.dentistry.utoronto.ca/",
        "link_must_contain": ["/listing/"],
        "row_keywords": ["Practice for sale"],  # skip the ~250 job ads
        "evaluate_start_page": False,  # 292-row table is too long to judge in one go
        "max_depth": 1,
        "max_pages": 60,
    },
]

CRITERIA = """
Find any items, listings, announcements, or updates that meet ALL of these conditions:
- It is a dental practice or clinic FOR SALE (not a job ad, lease, or office-space notice).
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
- It needs at least 4 operatories, and the operatory count must be stated on the page.
- It needs to be a GP/general dentist practice (not orthodontic, endodontic, periodontal,
  denture, or hygiene-only).
"""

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


def normalize_url(url: str) -> str:
    """Drop #fragments so the same page isn't crawled twice."""
    return urldefrag(url.strip())[0]


def host_of(url: str) -> str:
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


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
    must = site.get("link_must_contain", [])
    if must and not any(good in lowered for good in must):
        return False
    return True


def links_from_rows(markdown: str, keywords: List[str]) -> List[str]:
    """Pull links only from lines of the page that mention one of the keywords."""
    wanted = [k.lower() for k in keywords]
    found: List[str] = []
    for line in markdown.splitlines():
        if any(k in line.lower() for k in wanted):
            found.extend(re.findall(r"\((https?://[^)\s]+)\)", line))
    return found


def candidate_links(result, site: dict) -> List[str]:
    """Links on a crawled page that we might follow."""
    if site.get("row_keywords"):
        return links_from_rows(str(result.markdown), site["row_keywords"])
    hrefs = []
    for link in (result.links or {}).get("internal", []):
        href = link.get("href") if isinstance(link, dict) else None
        if href:
            hrefs.append(href)
    return hrefs


def build_start_page_actions(steps: dict) -> tuple[list[str], str | None]:
    """Turn a site's browser_steps into crawl4ai (js_code, wait_for) values.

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

  // Remember how many result links exist now; sessionStorage survives a page reload.
  try {{
    if (linkSelector) {{
      sessionStorage.setItem('__crawl_baseline', String(document.querySelectorAll(linkSelector).length));
    }}
  }} catch (e) {{}}

  let chosenSelect = null;
  if (wantOption) {{
    for (const sel of document.querySelectorAll('select')) {{
      const opt = [...sel.options].find(o => o.text.trim().toLowerCase() === wantOption)
               || [...sel.options].find(o => o.text.trim().toLowerCase().includes(wantOption));
      if (opt) {{ sel.value = opt.value; opt.selected = true; chosenSelect = sel; break; }}
    }}
  }}

  if (wantButton) {{
    // A button's label may be its text, value, alt text (image buttons), title or aria-label.
    const labels = e => [
      e.value, e.innerText, e.textContent, e.alt, e.title,
      e.getAttribute && e.getAttribute('aria-label'),
      ...[...(e.querySelectorAll ? e.querySelectorAll('img') : [])].map(i => i.alt),
    ].filter(Boolean).map(x => String(x).trim().toLowerCase());

    const btn = [...document.querySelectorAll(
      'button, input[type=submit], input[type=button], input[type=image], a'
    )].find(e => labels(e).includes(wantButton));

    if (btn) {{
      // Click on a short delay so this script finishes before any page reload starts.
      setTimeout(() => btn.click(), 100);
    }} else if (chosenSelect) {{
      // No button found: some pages react to the dropdown change by itself.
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


async def crawl_site(
    crawler: AsyncWebCrawler,
    site: dict,
    run_cfg: CrawlerRunConfig,
    start_cfg: CrawlerRunConfig | None = None,
) -> dict[str, str]:
    """Breadth-first crawl: start page, then its links, then their links, etc."""
    start_url = normalize_url(site["url"])
    start_host = host_of(start_url)
    max_depth = site.get("max_depth", DEFAULT_MAX_DEPTH)
    max_pages = site.get("max_pages", DEFAULT_MAX_PAGES)
    evaluate_start = site.get("evaluate_start_page", True)

    pages: dict[str, str] = {}
    crawled = 0
    seen: set[str] = {start_url}
    queue: deque[tuple[str, int]] = deque([(start_url, 0)])

    while queue and crawled < max_pages:
        url, depth = queue.popleft()
        try:
            # Browser steps (dropdown + button) apply to the start page only.
            cfg = start_cfg if (depth == 0 and start_cfg) else run_cfg
            result = await crawler.arun(url=url, config=cfg)
        except Exception as exc:
            print(f"[ERROR] Exception crawling {url}: {exc}")
            continue

        if not (result.success and result.markdown):
            print(f"[WARN] Failed to crawl {url}: {result.error_message}")
            continue

        crawled += 1
        print(f"[CRAWL] depth={depth} {url}")
        if depth > 0 or evaluate_start:
            pages[url] = str(result.markdown)[:25000]

        if depth >= max_depth:
            continue

        queued = 0
        for href in candidate_links(result, site):
            href = normalize_url(href)
            if href in seen or not should_follow(href, start_host, site):
                continue
            seen.add(href)
            queue.append((href, depth + 1))
            queued += 1
        if depth == 0:
            print(f"[CRAWL] {start_host}: start page gave {queued} link(s) to follow.")

    print(f"[CRAWL] {start_host}: crawled {crawled} page(s), {len(pages)} to evaluate.")
    return pages


async def fetch_pages(sites: List[dict]) -> dict[str, str]:
    browser_cfg = BrowserConfig(headless=True, verbose=False)
    cfg_kwargs = dict(
        cache_mode=CacheMode.BYPASS,
        word_count_threshold=20,
        delay_before_return_html=2.0,  # give JS-rendered listings time to load
    )
    if RESPECT_ROBOTS_TXT:
        cfg_kwargs["check_robots_txt"] = True
    run_cfg = CrawlerRunConfig(**cfg_kwargs)

    pages: dict[str, str] = {}
    async with AsyncWebCrawler(config=browser_cfg) as crawler:
        for site in sites:
            start_cfg = None
            if site.get("browser_steps"):
                js_code, wait_for = build_start_page_actions(site["browser_steps"])
                start_kwargs = dict(cfg_kwargs, js_code=js_code)
                if wait_for:
                    start_kwargs["wait_for"] = wait_for
                start_cfg = CrawlerRunConfig(**start_kwargs)
            try:
                pages.update(await crawl_site(crawler, site, run_cfg, start_cfg))
            except Exception as exc:
                # One broken site shouldn't stop the others.
                print(f"[ERROR] Site failed {site['url']}: {exc}")

    return pages


def evaluate_page_with_gemini(client: genai.Client, url: str, markdown_text: str) -> PageEvaluation:
    prompt = f"""
You are a strict data filter. Evaluate the webpage content below against the user's criteria.
The page may be a listings index or a single listing's detail page.
Only set has_match=true if there is concrete evidence in the content matching the criteria.

CRITERIA:
{CRITERIA}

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


def needs_evaluation(entry: dict | None, today: date) -> bool:
    if not entry:
        return True  # never seen
    if entry.get("alerted"):
        return False  # already told you; never again
    if entry.get("pending"):
        return True  # matched earlier but the alert wasn't sent yet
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


def send_ntfy_alert(findings: list[tuple[str, PageEvaluation]]) -> list[str]:
    """Send one short notification per matching page, so none get cut off.

    Tapping a notification opens that page (via the Click header).
    Returns the URLs that were actually sent, so only those are marked as seen.
    """
    topic = os.environ["NTFY_TOPIC"]
    to_send = findings[:MAX_ALERTS_PER_RUN]
    sent: list[str] = []

    for url, evaluation in to_send:
        lines = []
        for item in evaluation.matches[:3]:
            lines.append(f"{_clip(item.title, 100)}")
            lines.append(_clip(item.details, 250))
            lines.append("")
        lines.append(url)
        body = "\n".join(lines).strip()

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


def evaluate_with_retry(client: genai.Client, url: str, content: str) -> PageEvaluation | None:
    """Evaluate one page; retry once after a pause (rate limits), else give up on it."""
    for attempt in (1, 2):
        try:
            return evaluate_page_with_gemini(client, url, content)
        except Exception as exc:
            print(f"[ERROR] Gemini attempt {attempt} failed for {url}: {exc}")
            if attempt == 1:
                time.sleep(GEMINI_RETRY_WAIT_SECONDS)
    return None


async def main() -> None:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY environment variable.")

    client = genai.Client(api_key=api_key)
    today = date.today()
    today_iso = today.isoformat()

    seen = load_seen()
    print(f"[MEMORY] {len(seen)} page(s) remembered from earlier runs.")

    try:
        pages = await fetch_pages(SITES)

        # Note which remembered pages are still on the sites (for pruning later).
        for url in pages:
            if url in seen:
                seen[url]["last_seen"] = today_iso

        findings: list[tuple[str, PageEvaluation]] = []
        skipped = 0
        for url, content in pages.items():
            if not needs_evaluation(seen.get(url), today):
                skipped += 1
                continue

            evaluation = evaluate_with_retry(client, url, content)
            time.sleep(GEMINI_DELAY_SECONDS)
            if evaluation is None:
                continue  # failed twice: leave it unrecorded so tomorrow retries it

            entry = seen.setdefault(url, {"first_seen": today_iso, "alerted": False})
            entry["last_seen"] = today_iso
            entry["last_checked"] = today_iso
            if evaluation.has_match and evaluation.matches:
                entry["pending"] = True  # cleared once the alert is really sent
                findings.append((url, evaluation))

        if findings:
            sent = send_ntfy_alert(findings)
            for url in sent:
                seen[url]["alerted"] = True
                seen[url]["pending"] = False
            print(f"Sent alerts for {len(sent)} of {len(findings)} matching page(s).")
        else:
            print("No new matches found today. No alert sent.")

        print(f"[MEMORY] Skipped {skipped} already-handled page(s); "
              f"evaluated {len(pages) - skipped}.")
    finally:
        save_seen(prune_seen(seen, today))
        print(f"[MEMORY] Saved {SEEN_FILE.name}.")


if __name__ == "__main__":
    asyncio.run(main())
