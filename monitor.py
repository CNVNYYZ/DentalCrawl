import asyncio
import os
import time
from typing import List, Optional

import requests
from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
from crawl4ai.deep_crawling import BestFirstCrawlingStrategy
from crawl4ai.deep_crawling.scorers import KeywordRelevanceScorer
from google import genai
from google.genai import types
from google.genai.errors import ClientError
from pydantic import BaseModel, Field

URLS: List[str] = [
    "https://www.ppsales.com/listings/?jsf=epro-posts&tax=province:9",
    "https://tierthree.ca/listings/?filters=%5B%5B%22practice-type%22%2C%2217360%22%5D%2C%5B%22province%22%2C%2217359%22%5D%5D",
    "https://roicorp.com/practices-for-sale/dental/?listing_practice_type=0&listing_location=103",
    "https://listings.heapsanddoyle.com/?submit=1&province=ON&city&status&practice&revenue#results",
    "https://practice4sale.ca/practice-for-sale.aspx",
    "https://practiceops.dentistry.utoronto.ca/",
]

TEST_ONE_URL: "[https://roicorp.com/practices-for-sale/dental/?listing_practice_type=0&listing_location=103]"
FOLLOW_LINKS: bool = False
MAX_PAGES_PER_SITE: int = 2
MAX_CHARS_PER_PAGE: int = 5000

LINK_KEYWORDS: List[str] = [
    "ref.",
    "view listing",
    "ref#",
    "GO",
    "See More",
]

CRITERIA = """
Find any items, listings, announcements, or updates that meet ALL of these conditions:
- Location has to be in Greater Toronto Area.  This includes Toronto, Scarborough, Markham, Richmond hill.
- needs at least 4 operatories 
- needs to be a GP/general dentist practice
Ignore areas outside of 100km from Toronto.
"""

MODEL_NAME = "gemini-4-hydrogen"


class MatchItem(BaseModel):
    source_url: str = Field(description="Exact URL where the match was found")
    title: str = Field(description="Short title or summary of the matching item")
    details: str = Field(description="Key facts such as price, date, availability, or status")
    quote_or_context: str = Field(description="Brief supporting snippet from the page")


class BatchEvaluation(BaseModel):
    has_match: bool = Field(description="True only if at least one item strictly meets CRITERIA")
    matches: List[MatchItem] = Field(default_factory=list)


def get_target_urls() -> List[str]:
    if TEST_ONE_URL and TEST_ONE_URL.strip():
        return [TEST_ONE_URL.strip()]
    return URLS


async def fetch_pages(urls: List[str]) -> list[tuple[str, str]]:
    deep_strategy = None
    if FOLLOW_LINKS:
        scorer = KeywordRelevanceScorer(keywords=LINK_KEYWORDS, weight=0.7)
        deep_strategy = BestFirstCrawlingStrategy(
            max_depth=1,
            max_pages=MAX_PAGES_PER_SITE,
            include_external=False,
            url_scorer=scorer,
        )

    browser_cfg = BrowserConfig(headless=True, verbose=False)
    run_cfg = CrawlerRunConfig(
        cache_mode=CacheMode.BYPASS,
        word_count_threshold=20,
        deep_crawl_strategy=deep_strategy,
    )
    collected: list[tuple[str, str]] = []

    async with AsyncWebCrawler(config=browser_cfg) as crawler:
        for start_url in urls:
            try:
                raw_results = await crawler.arun(url=start_url, config=run_cfg)
                results = raw_results if isinstance(raw_results, list) else [raw_results]
                for res in results:
                    if res.success and res.markdown:
                        page_url = res.url or start_url
                        collected.append((page_url, res.markdown[:MAX_CHARS_PER_PAGE]))
                    elif not res.success:
                        print(f"[WARN] Failed to crawl {res.url or start_url}: {res.error_message}")
            except Exception as exc:
                print(f"[ERROR] Exception crawling {start_url}: {exc}")

    return collected


def evaluate_all_pages_in_one_call(
    client: genai.Client, pages: list[tuple[str, str]], max_retries: int = 3
) -> BatchEvaluation:
    sections = []
    for idx, (url, markdown_text) in enumerate(pages, start=1):
        sections.append(f"--- PAGE {idx} ---\nURL: {url}\nCONTENT:\n{markdown_text}")

    combined_pages = "\n\n".join(sections)
    prompt = f"""
You are a strict data filter. Evaluate all webpage sections below against the user's criteria.
Only set has_match=true if there is concrete evidence in the content matching the criteria.
Include the exact source_url for each matching item.

CRITERIA:
{CRITERIA}

PAGES:
{combined_pages}
""".strip()

    for attempt in range(max_retries):
        try:
            response = client.models.generate_content(
                model=MODEL_NAME,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=BatchEvaluation,
                    temperature=0.1,
                ),
            )
            if response.parsed and isinstance(response.parsed, BatchEvaluation):
                return response.parsed
            return BatchEvaluation.model_validate_json(response.text)
        except ClientError as exc:
            if exc.code == 429 and attempt < max_retries - 1:
                wait_sec = 25 * (attempt + 1)
                print(f"[RATE LIMIT] 429 received; waiting {wait_sec}s before retry...")
                time.sleep(wait_sec)
            else:
                raise


def send_ntfy_alert(evaluation: BatchEvaluation) -> None:
    topic = os.environ["NTFY_TOPIC"]

    lines = []
    for item in evaluation.matches:
        lines.append(f"Site: {item.source_url}")
        lines.append(f"- {item.title} ({item.details})")
        lines.append(f"  {item.quote_or_context}")
        lines.append("")

    body_text = "\n".join(lines).strip()

    resp = requests.post(
        f"https://ntfy.sh/{topic}",
        data=body_text.encode("utf-8"),
        headers={
            "Title": f"Found {len(evaluation.matches)} match(es)",
            "Priority": "default",
            "Tags": "mag",
        },
        timeout=15,
    )
    resp.raise_for_status()


async def main() -> None:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY environment variable.")

    target_urls = get_target_urls()
    pages = await fetch_pages(target_urls)
    print(f"Fetched {len(pages)} page(s).")

    if not pages:
        print("No pages fetched. No alert sent.")
        return

    client = genai.Client(api_key=api_key)
    evaluation = evaluate_all_pages_in_one_call(client, pages)
    print(f"[EVAL] has_match={evaluation.has_match} ({len(evaluation.matches)} match(es))")

    if evaluation.has_match and evaluation.matches:
        send_ntfy_alert(evaluation)
        print("Sent ntfy alert.")
    else:
        print("No matches found today. No alert sent.")


if __name__ == "__main__":
    asyncio.run(main())
