import asyncio
import os
import time
from collections import deque
from typing import List
from urllib.parse import urldefrag, urlparse

import requests
from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

URLS: List[str] = [
    "https://www.ppsales.com/listings/?jsf=epro-posts&tax=province:9",
    "https://tierthree.ca/listings/?filters=%5B%5B%22practice-type%22%2C%2217360%22%5D%2C%5B%22province%22%2C%2217359%22%5D%5D",
    "https://roicorp.com/practices-for-sale/dental/?listing_practice_type=0&listing_location=103",
    "https://listings.heapsanddoyle.com/?submit=1&province=ON&city&status&practice&revenue#results",
    "https://practice4sale.ca/practice-for-sale.aspx",
    "https://practiceops.dentistry.utoronto.ca/"
]

CRITERIA = """
Find any items, listings, announcements, or updates that meet ALL of these conditions:
- Location has to be in Greater Toronto Area.  This includes Toronto, Scarborough, Markham, Richmond hill.
- needs at least 5 operatories
- needs to be a GP/general dentist practice
Ignore areas outside of 100km from Toronto.

"""

MODEL_NAME = "gemini-3.5-flash-lite"

# ---- Link-following settings -------------------------------------------------
# How many clicks deep to go from the starting page (0 = starting page only,
# 1 = starting page + links on it, 2 = links of those pages, ...).
MAX_DEPTH = 1

# Hard cap on pages crawled per starting URL. Protects your Gemini quota and
# keeps the GitHub Action fast. Each page = one Gemini call.
MAX_PAGES_PER_SITE = 30

# Only follow a link if its URL contains at least one of these strings.
# Leave empty ([]) to follow every same-site link (noisy: menus, footers, etc.).
# Check a real listing's URL on the site and adjust this if needed.
LINK_MUST_CONTAIN: List[str] = ["/listings/"]

# Never follow links containing any of these strings.
LINK_MUST_NOT_CONTAIN: List[str] = [
    "login", "logout", "register", "cart", "checkout", "wp-admin",
    "mailto:", "tel:", "javascript:",
]

SKIP_EXTENSIONS = (
    ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg",
    ".zip", ".doc", ".docx", ".xls", ".xlsx", ".mp4", ".css", ".js",
)

# Pause between Gemini calls (seconds) to stay under rate limits.
GEMINI_DELAY_SECONDS = 1.0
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


def should_follow(link_url: str, start_host: str) -> bool:
    parsed = urlparse(link_url)
    if parsed.scheme not in ("http", "https"):
        return False
    if host_of(link_url) != start_host:
        return False  # stay on the same website
    lowered = link_url.lower()
    if parsed.path.lower().endswith(SKIP_EXTENSIONS):
        return False
    if any(bad in lowered for bad in LINK_MUST_NOT_CONTAIN):
        return False
    if LINK_MUST_CONTAIN and not any(good in lowered for good in LINK_MUST_CONTAIN):
        return False
    return True


async def crawl_site(
    crawler: AsyncWebCrawler, start_url: str, run_cfg: CrawlerRunConfig
) -> dict[str, str]:
    """Breadth-first crawl: start page, then its links, then their links, etc."""
    start_url = normalize_url(start_url)
    start_host = host_of(start_url)

    pages: dict[str, str] = {}
    seen: set[str] = {start_url}
    queue: deque[tuple[str, int]] = deque([(start_url, 0)])

    while queue and len(pages) < MAX_PAGES_PER_SITE:
        url, depth = queue.popleft()
        try:
            result = await crawler.arun(url=url, config=run_cfg)
        except Exception as exc:
            print(f"[ERROR] Exception crawling {url}: {exc}")
            continue

        if not (result.success and result.markdown):
            print(f"[WARN] Failed to crawl {url}: {result.error_message}")
            continue

        pages[url] = result.markdown[:25000]
        print(f"[CRAWL] depth={depth} {url}")

        if depth >= MAX_DEPTH:
            continue

        for link in (result.links or {}).get("internal", []):
            href = link.get("href") if isinstance(link, dict) else None
            if not href:
                continue
            href = normalize_url(href)
            if href in seen or not should_follow(href, start_host):
                continue
            seen.add(href)
            queue.append((href, depth + 1))

    print(f"[CRAWL] {start_url}: collected {len(pages)} page(s).")
    return pages


async def fetch_pages(urls: List[str]) -> dict[str, str]:
    browser_cfg = BrowserConfig(headless=True, verbose=False)
    run_cfg = CrawlerRunConfig(
        cache_mode=CacheMode.BYPASS,
        word_count_threshold=20,
        delay_before_return_html=2.0,  # give JS-rendered listings time to load
    )
    pages: dict[str, str] = {}

    async with AsyncWebCrawler(config=browser_cfg) as crawler:
        for url in urls:
            pages.update(await crawl_site(crawler, url, run_cfg))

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


async def main() -> None:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY environment variable.")

    client = genai.Client(api_key=api_key)
    pages = await fetch_pages(URLS)

    findings: list[tuple[str, PageEvaluation]] = []
    for url, content in pages.items():
        try:
            evaluation = evaluate_page_with_gemini(client, url, content)
        except Exception as exc:
            # One bad page (rate limit, parse error) shouldn't kill the whole run.
            print(f"[ERROR] Gemini evaluation failed for {url}: {exc}")
            continue
        if evaluation.has_match and evaluation.matches:
            findings.append((url, evaluation))
        time.sleep(GEMINI_DELAY_SECONDS)

    if findings:
        send_ntfy_alert(findings)
        print(f"Sent ntfy alert with matches from {len(findings)} page(s).")
    else:
        print(f"No matches found today across {len(pages)} page(s). No alert sent.")


if __name__ == "__main__":
    asyncio.run(main())
