import asyncio
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import List

from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

# 1. Configure your 7 target URLs and matching criteria
URLS: List[str] = [
    "https://www.ppsales.com/listings/?jsf=epro-posts&tax=province:9"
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


async def fetch_pages(urls: List[str]) -> dict[str, str]:
    browser_cfg = BrowserConfig(headless=True, verbose=False)
    run_cfg = CrawlerRunConfig(
        cache_mode=CacheMode.BYPASS,
        word_count_threshold=20,
    )
    pages: dict[str, str] = {}

    async with AsyncWebCrawler(config=browser_cfg) as crawler:
        for url in urls:
            try:
                result = await crawler.arun(url=url, config=run_cfg)
                if result.success and result.markdown:
                    # Trim very long pages to keep prompts fast and within free-tier limits
                    pages[url] = result.markdown[:25000]
                else:
                    print(f"[WARN] Failed to crawl {url}: {result.error_message}")
            except Exception as exc:
                print(f"[ERROR] Exception crawling {url}: {exc}")

    return pages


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


def send_gmail_alert(findings: list[tuple[str, PageEvaluation]]) -> None:
    gmail_sender = os.environ["GMAIL_SENDER"]
    gmail_app_password = os.environ["GMAIL_APP_PASSWORD"]
    gmail_recipient = os.environ.get("GMAIL_RECIPIENT", gmail_sender)

    lines = ["The daily website monitor found matches for your criteria:\n"]
    for url, evaluation in findings:
        lines.append(f"URL: {url}")
        for item in evaluation.matches:
            lines.append(f"  - {item.title}")
            lines.append(f"    Details: {item.details}")
            lines.append(f"    Context: {item.quote_or_context}")
        lines.append("")

    body_text = "\n".join(lines)

    msg = MIMEMultipart()
    msg["From"] = gmail_sender
    msg["To"] = gmail_recipient
    msg["Subject"] = f"Website Monitor Alert: Matches found on {len(findings)} site(s)"
    msg.attach(MIMEText(body_text, "plain"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(gmail_sender, gmail_app_password)
        server.send_message(msg)


async def main() -> None:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY environment variable.")

    client = genai.Client(api_key=api_key)
    pages = await fetch_pages(URLS)

    findings: list[tuple[str, PageEvaluation]] = []
    for url, content in pages.items():
        evaluation = evaluate_page_with_gemini(client, url, content)
        if evaluation.has_match and evaluation.matches:
            findings.append((url, evaluation))

    if findings:
        send_gmail_alert(findings)
        print(f"Sent Gmail alert with matches from {len(findings)} URL(s).")
    else:
        print("No matches found today. No email sent.")


if __name__ == "__main__":
    asyncio.run(main())
