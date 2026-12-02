import asyncio
import os
from typing import List

import requests
from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
from crawl4ai.deep_crawling import BestFirstCrawlingStrategy
from crawl4ai.deep_crawling.scorers import KeywordRelevanceScorer
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

URLS: List[str] = [
    "https://www.ppsales.com/listings/?jsf=epro-posts&tax=province:9",
    "https://tierthree.ca/listings/?filters=%5B%5B%22practice-type%22%2C%2217360%22%5D%2C%5B%22province%22%2C%2217359%22%5D%5D",
    "https://roicorp.com/practices-for-sale/dental/?listing_practice_type=0&listing_location=103",
    "https://listings.heapsanddoyle.com/?submit=1&province=ON&city&status&practice&revenue#results",
    "https://practice4sale.ca/practice-for-sale.aspx",
    "https://practiceops.dentistry.utoronto.ca/",
]

# Set to a single URL string (e.g. "https://example.com/page-1") to test one site only.
# Set to None to scan all URLs in URLS.
TEST_ONE_URL: "[https://roicorp.com/practices-for-sale/dental/?listing_practice_type=0&listing_location=103]"

# Set to False during quick testing to fetch only the exact page(s) without following links.
FOLLOW_LINKS: bool = True

# Keywords used to prioritize which linked pages to follow first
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

MODEL_NAME = "gemini-3.5-flash-lite"


class MatchItem(BaseModel):
    title: str = Field(description="Short title or summary of the matching item")
    details: str = Field(description="Key facts such as price, date, availability, or status")
    quote_or_context: str = Field(description="Brief supporting snippet from the page")


class PageEvaluation(BaseModel):
    has_match: bool = Field(description="True only if at least one item strictly meets CRITERIA")
    matches: List[MatchItem] = Field(default_factory=list)


async def fetch_pages(urls: List[str]) -> list[tuple[str, str]]:
    scorer = KeywordRelevanceScorer(keywords=LINK_KEYWORDS, weight=0.7)
    deep_strategy = BestFirstCrawlingStrategy(
        max_depth=1,
        max_pages=8,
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
                        collected.append((page_url, res.markdown[:20000]))
                    elif not res.success:
                        print(f"[WARN] Failed to crawl {res.url or start_url}: {res.error_message}")
            except Exception as exc:
                print(f"[ERROR] Exception crawling {start_url}: {exc}")

    return collected


def evaluate_page_with_gemini(client: genai.Client, url: str, markdown_text: str) -> PageEvaluation:
    prompt = f"""
You are a strict data filter. Evaluate the webpage content below against the user's criteria.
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


def send_ntfy_alert(findings: list[tuple[str, PageEvaluation]]) -> None:
    topic = os.environ["NTFY_TOPIC"]

    lines = []
    for url, evaluation in findings:
        lines.append(f"Site: {url}")
        for item in evaluation.matches:
            lines.append(f"- {item.title} ({item.details})")
            lines.append(f"  {item.quote_or_context}")
        lines.append("")

    body_text = "\n".join(lines).strip()

    resp = requests.post(
        f"https://ntfy.sh/{topic}",
        data=body_text.encode("utf-8"),
        headers={
            "Title": f"Matches on {len(findings)} site(s)",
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

    client = genai.Client(api_key=api_key)
    pages = await fetch_pages(URLS)

    findings: list[tuple[str, PageEvaluation]] = []
    for url, content in pages:
        evaluation = evaluate_page_with_gemini(client, url, content)
        if evaluation.has_match and evaluation.matches:
            findings.append((url, evaluation))

    if findings:
        send_ntfy_alert(findings)
        print(f"Sent ntfy alert with matches from {len(findings)} URL(s).")
    else:
        print("No matches found today. No alert sent.")


if __name__ == "__main__":
    asyncio.run(main())
