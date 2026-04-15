from __future__ import annotations

import argparse
import logging
import re
from pathlib import Path
from typing import Iterable
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from .models import ArticleRecord
from .utils import (
    ARXIV_ID_RE,
    STOPWORDS,
    atomic_write_bytes,
    build_output_filename,
    build_search_url,
    configure_logging,
    dump_json,
    ensure_parent,
    load_jsonl,
    write_jsonl,
)

LOGGER = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf;q=0.8,*/*;q=0.7",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Upgrade-Insecure-Requests": "1",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/135.0.0.0 Safari/537.36"
    ),
}

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
Object.defineProperty(navigator, 'platform', { get: () => 'MacIntel' });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
window.chrome = window.chrome || { runtime: {} };
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_jsonl", type=Path, help="Path to the extracted JSONL file.")
    parser.add_argument(
        "--downloads-dir",
        type=Path,
        default=Path("downloads"),
        help="Directory where PDFs will be stored.",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=Path("logs/download.log"),
        help="Optional log file path.",
    )
    parser.add_argument("--limit", type=int, default=None, help="Process only the first N records.")
    parser.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout in seconds.")
    parser.add_argument("--force", action="store_true", help="Redownload even if a file already exists.")
    parser.add_argument("--show-browser", action="store_true", help="Show the Playwright browser window.")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging.")
    return parser.parse_args()


def build_candidate_urls(record: ArticleRecord) -> list[str]:
    candidates: list[str] = []
    if record.source_url:
        candidates.append(record.source_url)
        match = ARXIV_ID_RE.search(record.source_url)
        if record.source_url.startswith("https://arxiv.org/abs/") and match:
            candidates.insert(0, f"https://arxiv.org/pdf/{match.group(1)}.pdf")
    compact_block = record.bibliographic_block
    match = ARXIV_ID_RE.search(compact_block)
    if match:
        arxiv_pdf = f"https://arxiv.org/pdf/{match.group(1)}.pdf"
        if arxiv_pdf not in candidates:
            candidates.insert(0, arxiv_pdf)
    return candidates


def unwrap_search_result(url: str) -> str | None:
    if not url:
        return None
    parsed = urlparse(url)
    if parsed.scheme and parsed.scheme not in {"http", "https"}:
        return None
    if not parsed.scheme and not parsed.netloc:
        return None
    if "duckduckgo.com" not in parsed.netloc:
        return url
    query = parse_qs(parsed.query)
    if "uddg" in query and query["uddg"]:
        unwrapped = unquote(query["uddg"][0])
        parsed_unwrapped = urlparse(unwrapped)
        if parsed_unwrapped.scheme in {"http", "https"} and parsed_unwrapped.netloc:
            return unwrapped
    return None


def is_internal_search_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return True
    if any(host in parsed.netloc for host in ("duckduckgo.com", "google.com", "bing.com")):
        return True
    lowered = url.lower()
    return any(
        marker in lowered
        for marker in (
            "/error",
            "subject=error%20getting%20results",
            "duckduckgo.com/?q=",
            "html.duckduckgo.com/html/",
        )
    )


def query_terms(query: str) -> list[str]:
    tokens = [token.lower() for token in re.findall(r"[A-Za-z0-9-]{3,}", query)]
    return [token for token in tokens if token not in STOPWORDS]


def score_search_candidate(url: str, anchor_text: str, query: str) -> int:
    haystack = f"{anchor_text} {url}".lower()
    score = 0
    for token in query_terms(query):
        if token in haystack:
            score += 2
    for hint in (
        ".pdf",
        "arxiv.org",
        "doi.org",
        "mdpi.com",
        "frontiersin.org",
        "ieee.org",
        "springer.com",
        "nature.com",
        "sciencedirect.com",
        ".gov/",
        ".edu/",
        "researchgate.net",
    ):
        if hint in url.lower():
            score += 3
    if any(marker in url.lower() for marker in ("contact", "support", "help", "privacy", "terms")):
        score -= 4
    return score


def choose_best_search_candidate(candidates: list[tuple[str, str]], query: str) -> str | None:
    best_url: str | None = None
    best_score = -1
    for candidate, anchor_text in candidates:
        normalized = unwrap_search_result(candidate)
        if not normalized or is_internal_search_url(normalized):
            continue
        score = score_search_candidate(normalized, anchor_text, query)
        if score > best_score:
            best_score = score
            best_url = normalized
    if best_score < 2:
        return None
    return best_url


def resolve_search_result(client: httpx.Client, record: ArticleRecord) -> str | None:
    query = record.search_query or record.title or record.bibliographic_block
    search_url = record.source_url or build_search_url(query)
    response = client.get(search_url, headers=DEFAULT_HEADERS, follow_redirects=True)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    candidates: list[tuple[str, str]] = []
    for tag in soup.select("a[href]"):
        href = tag.get("href")
        if not href:
            continue
        candidate = urljoin(str(response.url), href)
        candidates.append((candidate, " ".join(tag.stripped_strings)))
    return choose_best_search_candidate(candidates, query)


def resolve_search_result_with_browser(record: ArticleRecord, headless: bool) -> str | None:
    from playwright.sync_api import sync_playwright

    query = record.search_query or record.title or record.bibliographic_block
    search_url = f"https://duckduckgo.com/?q={quote_plus(query)}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        context = browser.new_context(
            user_agent=DEFAULT_HEADERS["User-Agent"],
            locale="en-US",
            timezone_id="America/New_York",
            viewport={"width": 1440, "height": 900},
            java_script_enabled=True,
            extra_http_headers={"Accept-Language": DEFAULT_HEADERS["Accept-Language"]},
        )
        context.add_init_script(STEALTH_JS)
        page = context.new_page()
        page.goto(search_url, wait_until="domcontentloaded", timeout=60_000)
        try:
            page.wait_for_load_state("networkidle", timeout=7_500)
        except Exception:  # noqa: BLE001
            LOGGER.debug("Search page networkidle timeout for %s", search_url)
        anchors = page.eval_on_selector_all(
            "a[href]",
            """
            elements => elements.map(element => ({
              href: element.href,
              text: (element.innerText || element.textContent || '').trim()
            }))
            """,
        )
        context.close()
        browser.close()

    candidates: list[tuple[str, str]] = []
    for anchor in anchors:
        candidates.append((anchor.get("href", ""), anchor.get("text", "")))
    return choose_best_search_candidate(candidates, query)


def response_is_pdf(response: httpx.Response) -> bool:
    content_type = response.headers.get("content-type", "").lower()
    if "application/pdf" in content_type:
        return True
    prefix = response.content[:5]
    return prefix == b"%PDF-"


def discover_pdf_links(base_url: str, html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[str] = []

    def add_candidate(url: str | None) -> None:
        if not url:
            return
        absolute = urljoin(base_url, url)
        if absolute not in candidates:
            candidates.append(absolute)

    for tag in soup.select("meta[name='citation_pdf_url'], meta[name='dc.identifier'], link[type='application/pdf']"):
        add_candidate(tag.get("content") or tag.get("href"))
    for tag in soup.select("a[href], iframe[src], embed[src], object[data]"):
        href = tag.get("href") or tag.get("src") or tag.get("data")
        text = " ".join(tag.stripped_strings).lower()
        if not href:
            continue
        lowered = href.lower()
        if lowered.endswith(".pdf") or "/pdf/" in lowered or "download" in text or "full text" in text:
            add_candidate(href)
    return candidates


def try_download_pdf(client: httpx.Client, url: str) -> tuple[bytes, str] | None:
    response = client.get(url, headers=DEFAULT_HEADERS, follow_redirects=True)
    response.raise_for_status()
    if response_is_pdf(response):
        return response.content, str(response.url)
    return None


def try_pdf_candidates(client: httpx.Client, urls: Iterable[str]) -> tuple[bytes, str] | None:
    for url in urls:
        try:
            result = try_download_pdf(client, url)
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("PDF attempt failed for %s: %s", url, exc)
            continue
        if result is not None:
            return result
    return None


def render_html_to_pdf(url: str, output_path: Path, headless: bool) -> tuple[str, str | None]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        context = browser.new_context(
            user_agent=DEFAULT_HEADERS["User-Agent"],
            locale="en-US",
            timezone_id="America/New_York",
            viewport={"width": 1440, "height": 900},
            java_script_enabled=True,
            extra_http_headers={"Accept-Language": DEFAULT_HEADERS["Accept-Language"]},
        )
        context.add_init_script(STEALTH_JS)
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        try:
            page.wait_for_load_state("networkidle", timeout=7_500)
        except Exception:  # noqa: BLE001
            LOGGER.debug("networkidle timeout for %s; continuing with current DOM", url)
        page.emulate_media(media="screen")
        ensure_parent(output_path)
        page.pdf(path=str(output_path), print_background=True, format="Letter")
        final_url = page.url
        title = page.title()
        context.close()
        browser.close()
        return final_url, title


def metadata_path_for(pdf_path: Path) -> Path:
    return pdf_path.with_suffix(".json")


def persist_progress(path: Path, records: list[ArticleRecord]) -> None:
    write_jsonl(path, records)


def process_record(
    record: ArticleRecord,
    client: httpx.Client,
    downloads_dir: Path,
    force: bool,
    headless: bool,
) -> ArticleRecord:
    filename = build_output_filename(record)
    pdf_path = downloads_dir / filename
    sidecar_path = metadata_path_for(pdf_path)

    if pdf_path.exists() and not force:
        record.download_status = "already_exists"
        record.saved_pdf_path = str(pdf_path)
        record.metadata_path = str(sidecar_path) if sidecar_path.exists() else None
        record.download_notes = "File already exists; skipped redownload."
        return record

    if not record.source_url:
        record.download_status = "skipped_missing_url"
        record.download_notes = "No source URL was available in the extracted record."
        return record

    working_url = record.source_url
    if record.source_url_kind == "search":
        try:
            resolved = resolve_search_result(client, record)
        except Exception as exc:  # noqa: BLE001
            record.download_status = "failed"
            record.download_notes = f"Search resolution failed: {exc}"
            return record
        if not resolved:
            try:
                resolved = resolve_search_result_with_browser(record, headless=headless)
            except Exception as exc:  # noqa: BLE001
                record.download_status = "failed"
                record.download_notes = f"Browser search resolution failed: {exc}"
                return record
        if not resolved:
            record.download_status = "failed"
            record.download_notes = "Search URL did not resolve to a usable article link."
            return record
        working_url = resolved
        LOGGER.debug("Resolved search query %r to %s", record.search_query, working_url)

    parsed_working_url = urlparse(working_url)
    if parsed_working_url.scheme not in {"http", "https"} or not parsed_working_url.netloc:
        record.download_status = "failed"
        record.download_notes = f"Resolved URL was invalid: {working_url}"
        return record

    try:
        direct_result = try_pdf_candidates(client, build_candidate_urls(record.model_copy(update={"source_url": working_url})))
        if direct_result is not None:
            pdf_bytes, resolved_url = direct_result
            atomic_write_bytes(pdf_path, pdf_bytes)
            metadata = {
                "bibliographic_block": record.bibliographic_block,
                "download_method": "direct_pdf",
                "original_url": record.source_url,
                "search_query": record.search_query,
                "resolved_url": resolved_url,
                "title": record.title,
                "year": record.year,
            }
            dump_json(sidecar_path, metadata)
            record.download_status = "downloaded_pdf"
            record.resolved_url = resolved_url
            record.saved_pdf_path = str(pdf_path)
            record.metadata_path = str(sidecar_path)
            record.rendered_from_html = False
            record.download_notes = None
            return record
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Direct PDF download failed for %s: %s", working_url, exc)

    try:
        response = client.get(working_url, headers=DEFAULT_HEADERS, follow_redirects=True)
        response.raise_for_status()
        if response_is_pdf(response):
            atomic_write_bytes(pdf_path, response.content)
            metadata = {
                "bibliographic_block": record.bibliographic_block,
                "download_method": "direct_pdf_after_html_attempt",
                "original_url": record.source_url,
                "search_query": record.search_query,
                "resolved_url": str(response.url),
                "title": record.title,
                "year": record.year,
            }
            dump_json(sidecar_path, metadata)
            record.download_status = "downloaded_pdf"
            record.resolved_url = str(response.url)
            record.saved_pdf_path = str(pdf_path)
            record.metadata_path = str(sidecar_path)
            record.rendered_from_html = False
            return record

        pdf_links = discover_pdf_links(str(response.url), response.text)
        discovered_result = try_pdf_candidates(client, pdf_links)
        if discovered_result is not None:
            pdf_bytes, resolved_url = discovered_result
            atomic_write_bytes(pdf_path, pdf_bytes)
            metadata = {
                "bibliographic_block": record.bibliographic_block,
                "download_method": "discovered_pdf_link",
                "original_url": record.source_url,
                "search_query": record.search_query,
                "resolved_url": resolved_url,
                "landing_page_url": str(response.url),
                "discovered_pdf_links": pdf_links,
                "title": record.title,
                "year": record.year,
            }
            dump_json(sidecar_path, metadata)
            record.download_status = "downloaded_pdf"
            record.resolved_url = resolved_url
            record.saved_pdf_path = str(pdf_path)
            record.metadata_path = str(sidecar_path)
            record.rendered_from_html = False
            record.page_title = None
            return record

        final_url, page_title = render_html_to_pdf(str(response.url), pdf_path, headless=headless)
        metadata = {
            "bibliographic_block": record.bibliographic_block,
            "download_method": "rendered_html",
            "original_url": record.source_url,
            "search_query": record.search_query,
            "resolved_url": final_url,
            "landing_page_url": str(response.url),
            "discovered_pdf_links": pdf_links,
            "page_title": page_title,
            "title": record.title,
            "year": record.year,
        }
        dump_json(sidecar_path, metadata)
        record.download_status = "rendered_html"
        record.resolved_url = final_url
        record.saved_pdf_path = str(pdf_path)
        record.metadata_path = str(sidecar_path)
        record.rendered_from_html = True
        record.page_title = page_title
        record.download_notes = "No direct PDF found; rendered landing page to PDF."
        return record
    except Exception as exc:  # noqa: BLE001
        record.download_status = "failed"
        record.download_notes = str(exc)
        LOGGER.exception("Record failed for %s", record.source_url)
        return record


def main() -> int:
    args = parse_args()
    configure_logging(args.log_file, verbose=args.verbose)
    records = load_jsonl(args.input_jsonl)
    if args.limit is not None:
        records = records[: args.limit]
    args.downloads_dir.mkdir(parents=True, exist_ok=True)

    LOGGER.info("Processing %s records from %s", len(records), args.input_jsonl)
    updated_records = list(records)
    with httpx.Client(timeout=args.timeout, follow_redirects=True) as client:
        for index, record in enumerate(updated_records):
            LOGGER.info("Processing record %s/%s: %s", index + 1, len(updated_records), record.title or record.record_hash)
            updated_records[index] = process_record(
                record=record,
                client=client,
                downloads_dir=args.downloads_dir,
                force=args.force,
                headless=not args.show_browser,
            )
            persist_progress(args.input_jsonl, updated_records)

    counts: dict[str, int] = {}
    for record in updated_records:
        counts[record.download_status] = counts.get(record.download_status, 0) + 1
    LOGGER.info("Download summary: %s", counts)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
