import asyncio
import os
import re
import time
from collections import deque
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
        "max_depth": 1,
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
- Location has to be in Greater Toronto Area.  This includes Toronto, Scarborough, Markham, Richmond hill.
- needs at least 4 operatories 
- needs to be a GP/general dentist practice
Ignore areas outside of 100km from Toronto.

"""

MODEL_NAME = "gemini-3.5-flash-lite"

DEFAULT_MAX_DEPTH = 1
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


async def crawl_site(
    crawler: AsyncWebCrawler, site: dict, run_cfg: CrawlerRunConfig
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
            result = await crawler.arun(url=url, config=run_cfg)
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

        for href in candidate_links(result, site):
            href = normalize_url(href)
            if href in seen or not should_follow(href, start_host, site):
                continue
            seen.add(href)
            queue.append((href, depth + 1))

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
            try:
                pages.update(await crawl_site(crawler, site, run_cfg))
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


MAX_ALERTS_PER_RUN = 15  # safety cap on how many notifications one run can send


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text).split())  # collapse newlines/extra spaces
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _ascii(text: str) -> str:
    # HTTP headers can't carry most non-Latin characters; strip them from headers only.
    return text.encode("ascii", "ignore").decode("ascii").strip()


def send_ntfy_alert(findings: list[tuple[str, PageEvaluation]]) -> None:
    """Send one short notification per matching page, so none get cut off.

    Tapping a notification opens that page (via the Click header).
    """
    topic = os.environ["NTFY_TOPIC"]
    to_send = findings[:MAX_ALERTS_PER_RUN]

    for url, evaluation in to_send:
        lines = []
        for item in evaluation.matches[:3]:
            lines.append(f"{_clip(item.title, 100)}")
            lines.append(_clip(item.details, 250))
            lines.append("")
        lines.append(url)
        body = "\n".join(lines).strip()

        title = _ascii(_clip(evaluation.matches[0].title, 80)) or "Dental practice match"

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
        time.sleep(1)

    extra = len(findings) - len(to_send)
    if extra > 0:
        requests.post(
            f"https://ntfy.sh/{topic}",
            data=f"{extra} more matching page(s) not sent. Check the Actions log.".encode("utf-8"),
            headers={"Title": "More matches", "Tags": "mag"},
            timeout=15,
        ).raise_for_status()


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
    pages = await fetch_pages(SITES)

    findings: list[tuple[str, PageEvaluation]] = []
    for url, content in pages.items():
        evaluation = evaluate_with_retry(client, url, content)
        if evaluation and evaluation.has_match and evaluation.matches:
            findings.append((url, evaluation))
        time.sleep(GEMINI_DELAY_SECONDS)

    if findings:
        send_ntfy_alert(findings)
        print(f"Sent ntfy alerts for {len(findings)} matching page(s).")
    else:
        print(f"No matches found today across {len(pages)} page(s). No alert sent.")


if __name__ == "__main__":
    asyncio.run(main())
