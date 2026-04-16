import argparse
import concurrent.futures
import json
import logging
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from .constants import (
    BROWSER_GOTO_TIMEOUT_MS,
    BROWSER_LOCALE,
    BROWSER_NETWORK_IDLE_TIMEOUT_MS,
    BROWSER_TIMEZONE,
    BROWSER_VIEWPORT_HEIGHT,
    BROWSER_VIEWPORT_WIDTH,
    DEFAULT_CHAT_FILE,
    DEFAULT_DATABASE_PATH,
    DEFAULT_DEBUG_DIR,
    DEFAULT_DOWNLOADS_DIR,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_HTTP_HEADERS,
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    DEFAULT_LOG_FILE,
    DEFAULT_MANUAL_DIR,
    DEFAULT_REPORT_DIR,
    DEFAULT_WORKERS,
    GOOGLE_SEARCH_RESULTS_PER_PAGE,
    MANUAL_MATCH_MAX_RECORDS,
    MANUAL_MATCH_MIN_OVERLAP,
    PDF_FETCH_HTTP_ATTEMPTS,
    PLAYWRIGHT_STEALTH_JS,
    WORKER_THREAD_NAME_PREFIX,
)
from .db import Database
from .extract import extract_records_from_path
from .pdf_tools import (
    analyze_document_with_model,
    analyze_pdf_relevance_with_model,
    bytes_hashes,
    choose_final_metadata,
    extract_pdf_metadata,
    file_hashes,
    normalize_author_with_model,
    page_count,
    usage_to_cost_payload,
)
from .reporting import generate_manual_fetch_html, generate_report
from .utils import (
    ARXIV_ID_RE,
    atomic_write_bytes,
    build_search_url,
    configure_logging,
    current_thread_label,
    ensure_parent,
)

LOGGER = logging.getLogger(__name__)

HASH_PDF_RE = re.compile(r"^[0-9a-f]{64}\.pdf$")
RECORD_HASH_RE = re.compile(r"\b([0-9a-f]{16})\b")
TOKEN_RE = re.compile(r"[A-Za-z0-9]{3,}")


@dataclass
class StoredDocument:
    sha256: str
    md5: str
    storage_path: Path
    file_size_bytes: int
    page_count: int | None
    is_new: bool


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--chat-file", type=Path, default=DEFAULT_CHAT_FILE, help="Path to the input chat export JSON file.")
    parser.add_argument("--database", type=Path, default=DEFAULT_DATABASE_PATH, help="Path to the SQLite database used for caching and reports.")
    parser.add_argument("--downloads-dir", type=Path, default=DEFAULT_DOWNLOADS_DIR, help="Directory where SHA256-named downloaded PDFs are stored.")
    parser.add_argument("--report-dir", type=Path, default=DEFAULT_REPORT_DIR, help="Directory where the HTML and XLSX reports are written.")
    parser.add_argument("--manual-dir", type=Path, default=DEFAULT_MANUAL_DIR, help="Directory where the manual fetch queue HTML file is written.")
    parser.add_argument("--log-file", type=Path, default=DEFAULT_LOG_FILE, help="Path to the run log file.")
    parser.add_argument("--timeout", type=float, default=DEFAULT_HTTP_TIMEOUT_SECONDS, help="HTTP timeout in seconds for network fetches.")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="Number of worker threads for downloads and document processing.")
    parser.add_argument("--limit", type=int, default=None, help="Maximum number of unresolved reference records to process this run.")
    parser.add_argument("--force", action="store_true", help="Reprocess records and documents even if cached results already exist.")
    parser.add_argument("--show-browser", action="store_true", help="Show the Playwright browser window instead of running it headless.")
    parser.add_argument("--always-use-ai", action="store_true", help="Run Gemini metadata extraction even when PDF metadata already looks usable.")
    parser.add_argument("--no-gemini", action="store_true", help="Disable all new Gemini requests and use only local PDF metadata and cached database state.")
    parser.add_argument("--model", default=DEFAULT_GEMINI_MODEL, help="Gemini model name to use for metadata and relevance analysis.")
    parser.add_argument("--debug", action="store_true", help="Write per-record debug JSON files for troubleshooting.")
    parser.add_argument("--verbose", action="store_true", help="Enable more detailed logging output.")
    return parser.parse_args()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_local_env_exports() -> dict[str, str]:
    exports: dict[str, str] = {}
    envrc_path = Path(".envrc")
    if not envrc_path.exists():
        return exports
    for line in envrc_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped.startswith("export ") or "=" not in stripped:
            continue
        name, value = stripped[len("export ") :].split("=", 1)
        exports[name.strip()] = value.strip().strip("'").strip('"')
    return exports


def get_config_var(*names: str) -> str | None:
    exports = load_local_env_exports()
    for name in names:
        value = os.environ.get(name) or exports.get(name)
        if value:
            return value
    return None


def get_google_search_config() -> tuple[str, str] | None:
    api_key = get_config_var("GCP_CUSTOM_SEARCH_KEY", "GOOGLE_SEARCH_API_KEY")
    cx = get_config_var("GCP_SEARCH_ENGINE_ID", "GOOGLE_SEARCH_CX")
    if api_key and cx:
        return api_key, cx
    return None


def require_gemini_api_key() -> str:
    api_key = get_config_var("GEMINI_API_KEY")
    if not api_key:
        raise SystemExit(
            "GEMINI_API_KEY is not set. The main pipeline requires Gemini-backed PDF analysis."
        )
    return api_key


def row_to_search_context(row: Any) -> dict[str, Any]:
    return {
        "record_hash": row["record_hash"],
        "title": row["title"],
        "search_query": row["search_query"],
        "source_url": row["source_url"],
        "bibliographic_block": row["bibliographic_block"],
    }


def write_debug_json(args: argparse.Namespace, category: str, stem: str, payload: dict[str, Any]) -> None:
    if not args.debug:
        return
    path = DEFAULT_DEBUG_DIR / category / f"{stem}.json"
    ensure_parent(path)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def tokenize(text: str) -> set[str]:
    return {token.lower() for token in TOKEN_RE.findall(text) if len(token) >= 3}


def log_url_fetch(
    db: Database,
    *,
    record_hash: str | None,
    url: str,
    fetch_method: str,
    stage: str,
    result: str,
    http_status: int | None,
    content_type: str | None,
    resolved_url: str | None,
    duration_ms: float | None,
    notes: str | None,
) -> None:
    thread_label = current_thread_label()
    db.insert_url_fetch_log(
        record_hash=record_hash,
        url=url,
        fetch_method=fetch_method,
        stage=stage,
        result=result,
        http_status=http_status,
        content_type=content_type,
        resolved_url=resolved_url,
        duration_ms=duration_ms,
        thread_label=thread_label,
        notes=notes,
        now_iso=utc_now_iso(),
    )
    LOGGER.info(
        "URL fetch thread=%s method=%s stage=%s result=%s status=%s duration_ms=%s url=%s",
        thread_label,
        fetch_method,
        stage,
        result,
        http_status,
        f"{duration_ms:.1f}" if duration_ms is not None else "n/a",
        resolved_url or url,
    )


def normalize_downloaded_bytes(
    db: Database,
    *,
    payload: bytes,
    downloads_dir: Path,
    first_source_url: str | None,
    ingest_source: str,
    original_filename: str | None,
) -> StoredDocument:
    sha256, md5, size_bytes = bytes_hashes(payload)
    storage_path = downloads_dir / f"{sha256}.pdf"
    is_new = not storage_path.exists()
    if is_new:
        atomic_write_bytes(storage_path, payload)
    page_total = page_count(storage_path)
    db.upsert_document(
        sha256=sha256,
        md5=md5,
        file_size_bytes=size_bytes,
        storage_path=str(storage_path),
        page_count=page_total,
        discovered_at=utc_now_iso(),
        first_source_url=first_source_url,
        content_type="application/pdf",
        original_filename=original_filename,
        ingest_source=ingest_source,
    )
    return StoredDocument(
        sha256=sha256,
        md5=md5,
        storage_path=storage_path,
        file_size_bytes=size_bytes,
        page_count=page_total,
        is_new=is_new,
    )


def ingest_existing_pdf_file(
    db: Database,
    *,
    path: Path,
    downloads_dir: Path,
    ingest_source: str,
) -> StoredDocument:
    sha256, md5, size_bytes = file_hashes(path)
    storage_path = downloads_dir / f"{sha256}.pdf"
    is_new = not storage_path.exists()
    if path.resolve() != storage_path.resolve():
        if storage_path.exists():
            path.unlink()
        else:
            path.replace(storage_path)
    page_total = page_count(storage_path)
    db.upsert_document(
        sha256=sha256,
        md5=md5,
        file_size_bytes=size_bytes,
        storage_path=str(storage_path),
        page_count=page_total,
        discovered_at=utc_now_iso(),
        first_source_url=None,
        content_type="application/pdf",
        original_filename=path.name,
        ingest_source=ingest_source,
    )
    return StoredDocument(
        sha256=sha256,
        md5=md5,
        storage_path=storage_path,
        file_size_bytes=size_bytes,
        page_count=page_total,
        is_new=is_new,
    )


def related_reference_rows(db: Database, sha256: str) -> list[Any]:
    return list(
        db.connection().execute(
            """
            SELECT rr.*
            FROM reference_records rr
            JOIN reference_record_documents rrd ON rr.record_hash = rrd.record_hash
            WHERE rrd.sha256 = ?
            ORDER BY rr.record_hash
            """,
            (sha256,),
        ).fetchall()
    )


def analyze_stored_document(
    db: Database,
    *,
    sha256: str,
    force: bool,
    always_use_ai: bool,
    model: str,
    args: argparse.Namespace,
) -> None:
    if db.document_has_processing(sha256) and not force:
        return

    document = db.fetch_document(sha256)
    if document is None:
        return
    pdf_path = Path(document["storage_path"])
    if not pdf_path.exists():
        LOGGER.warning("Stored PDF is missing on disk: %s", pdf_path)
        return

    pdf_metadata = extract_pdf_metadata(pdf_path)
    now_iso = utc_now_iso()
    db.upsert_pdf_metadata(sha256, pdf_metadata.model_dump(), now_iso)

    reference_rows = related_reference_rows(db, sha256)
    search_context = {
        "references": [row_to_search_context(row) for row in reference_rows],
        "storage_path": str(pdf_path),
        "sha256": sha256,
    }
    primary_record_hash = reference_rows[0]["record_hash"] if reference_rows else None

    ai_result = None
    author_result = None
    relevance_result = None
    if args.no_gemini:
        LOGGER.info("Skipping Gemini analysis for %s because --no-gemini is enabled", sha256)
    elif always_use_ai or pdf_metadata.metadata_quality != "useful":
        ai_result, ai_usage, ai_call_logs = analyze_document_with_model(
            pdf_metadata=pdf_metadata,
            search_context=search_context,
            model=model,
        )
        for call_log in ai_call_logs:
            db.insert_gemini_call_log(
                {
                    **call_log,
                    "sha256": sha256,
                    "record_hash": primary_record_hash,
                    "created_at": now_iso,
                }
            )
        if ai_result is not None:
            db.upsert_ai_metadata(
                sha256,
                {
                    "model_name": model,
                    "title_ai": ai_result.title,
                    "authors_ai": ai_result.authors,
                    "year_ai": ai_result.year,
                    "document_type_ai": ai_result.document_type,
                    "organization_ai": ai_result.organization_name,
                    "organization_acronym_ai": ai_result.organization_acronym,
                    "author_token_ai": ai_result.author_token,
                    "confidence": ai_result.confidence,
                    "reasoning_notes": ai_result.reasoning_notes,
                    "prompt_context": search_context,
                    "raw_response": ai_result.model_dump(),
                },
                now_iso,
            )
            cost_payload = usage_to_cost_payload(model, ai_usage)
            if cost_payload is not None:
                db.insert_ai_usage(sha256, cost_payload, now_iso)

            author_result, author_usage, author_call_logs = normalize_author_with_model(
                author_candidates=ai_result.authors or pdf_metadata.authors_pdf,
                organization_name=ai_result.organization_name,
                organization_acronym=ai_result.organization_acronym,
                search_context=search_context,
                model=model,
            )
            for call_log in author_call_logs:
                db.insert_gemini_call_log(
                    {
                        **call_log,
                        "sha256": sha256,
                        "record_hash": primary_record_hash,
                        "created_at": now_iso,
                    }
                )
            author_cost_payload = usage_to_cost_payload(model, author_usage)
            if author_cost_payload is not None:
                db.insert_ai_usage(sha256, author_cost_payload, now_iso)

    gemini_file_cache = None
    if not args.no_gemini:
        relevance_result, relevance_usage, relevance_call_logs, gemini_file_cache = analyze_pdf_relevance_with_model(
            pdf_path=pdf_path,
            pdf_metadata=pdf_metadata,
            search_context=search_context,
            cached_file_name=document["gemini_file_name"],
            cached_file_uri=document["gemini_file_uri"],
            model=model,
        )
        for call_log in relevance_call_logs:
            db.insert_gemini_call_log(
                {
                    **call_log,
                    "sha256": sha256,
                    "record_hash": primary_record_hash,
                    "created_at": now_iso,
                }
            )
        if gemini_file_cache is not None:
            db.set_document_gemini_file(
                sha256,
                gemini_file_name=gemini_file_cache.get("gemini_file_name"),
                gemini_file_uri=gemini_file_cache.get("gemini_file_uri"),
                validated_at=now_iso,
            )
        if relevance_result is not None:
            db.upsert_document_relevance(
                sha256,
                model_name=model,
                relevance=relevance_result.model_dump(),
                now_iso=now_iso,
            )
            relevance_cost_payload = usage_to_cost_payload(model, relevance_usage)
            if relevance_cost_payload is not None:
                db.insert_ai_usage(sha256, relevance_cost_payload, now_iso)

    final_metadata = choose_final_metadata(
        pdf_metadata=pdf_metadata,
        ai_result=ai_result,
        author_result=author_result,
        always_use_ai=always_use_ai,
    )
    db.upsert_final_metadata(sha256, final_metadata.model_dump(), now_iso)
    write_debug_json(
        args,
        "documents",
        sha256,
        {
            "document": dict(document),
            "pdf_metadata": pdf_metadata.model_dump(),
            "ai_metadata": ai_result.model_dump() if ai_result else None,
            "author_normalization": author_result.model_dump() if author_result else None,
            "relevance": relevance_result.model_dump() if relevance_result else None,
            "gemini_file_cache": gemini_file_cache,
            "final_metadata": final_metadata.model_dump(),
            "search_context": search_context,
        },
    )


def _response_is_pdf(content_type: str | None, body: bytes) -> bool:
    lowered = (content_type or "").lower()
    return "application/pdf" in lowered or body[:5] == b"%PDF-"


def _try_download_pdf_httpx(client: httpx.Client, url: str) -> dict[str, Any]:
    response = client.get(url, headers=DEFAULT_HTTP_HEADERS, follow_redirects=True)
    content_type = response.headers.get("content-type")
    if response.status_code >= 400:
        response.raise_for_status()
    if _response_is_pdf(content_type, response.content):
        return {
            "result": "downloaded_pdf",
            "body": response.content,
            "resolved_url": str(response.url),
            "http_status": response.status_code,
            "content_type": content_type,
        }
    return {
        "result": "not_pdf",
        "body": None,
        "resolved_url": str(response.url),
        "http_status": response.status_code,
        "content_type": content_type,
    }


def _try_download_pdf_browser(
    url: str,
    *,
    headless: bool,
) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        context = browser.new_context(
            user_agent=DEFAULT_HTTP_HEADERS["User-Agent"],
            locale=BROWSER_LOCALE,
            timezone_id=BROWSER_TIMEZONE,
            viewport={"width": BROWSER_VIEWPORT_WIDTH, "height": BROWSER_VIEWPORT_HEIGHT},
            java_script_enabled=True,
            extra_http_headers={"Accept-Language": DEFAULT_HTTP_HEADERS["Accept-Language"]},
        )
        context.add_init_script(PLAYWRIGHT_STEALTH_JS)
        page = context.new_page()
        response = page.goto(url, wait_until="domcontentloaded", timeout=BROWSER_GOTO_TIMEOUT_MS)
        try:
            page.wait_for_load_state("networkidle", timeout=BROWSER_NETWORK_IDLE_TIMEOUT_MS)
        except Exception:  # noqa: BLE001
            LOGGER.info("Timed out waiting for network idle while browser-fetching %s", url)
        if response is None:
            context.close()
            browser.close()
            return {
                "result": "no_response",
                "body": None,
                "resolved_url": page.url,
                "http_status": None,
                "content_type": None,
            }
        content_type = response.headers.get("content-type")
        body = response.body()
        final_url = page.url
        status = response.status
        context.close()
        browser.close()
        if status >= 400:
            return {
                "result": "http_error",
                "body": None,
                "resolved_url": final_url,
                "http_status": status,
                "content_type": content_type,
            }
        if _response_is_pdf(content_type, body):
            return {
                "result": "downloaded_pdf",
                "body": body,
                "resolved_url": final_url,
                "http_status": status,
                "content_type": content_type,
            }
        return {
            "result": "not_pdf",
            "body": None,
            "resolved_url": final_url,
            "http_status": status,
            "content_type": content_type,
        }


def _extract_http_error_details(exc: Exception) -> tuple[int | None, str | None, str]:
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        return response.status_code, response.headers.get("content-type"), str(response.url)
    return None, None, ""


def fetch_pdf_with_fallback(
    db: Database,
    *,
    record_hash: str,
    client: httpx.Client,
    url: str,
    stage: str,
    args: argparse.Namespace,
) -> tuple[bytes, str, int | None, str | None, str] | None:
    for attempt in range(1, PDF_FETCH_HTTP_ATTEMPTS + 1):
        started_at = time.perf_counter()
        try:
            result = _try_download_pdf_httpx(client, url)
        except Exception as exc:  # noqa: BLE001
            duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
            http_status, content_type, resolved_url = _extract_http_error_details(exc)
            log_url_fetch(
                db,
                record_hash=record_hash,
                url=url,
                fetch_method="httpx",
                stage=stage,
                result="exception",
                http_status=http_status,
                content_type=content_type,
                resolved_url=resolved_url or None,
                duration_ms=duration_ms,
                notes=f"attempt={attempt}: {exc}",
            )
            continue
        duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
        if result["result"] == "downloaded_pdf":
            body = result["body"]
            resolved_url = result["resolved_url"]
            http_status = result["http_status"]
            content_type = result["content_type"]
            log_url_fetch(
                db,
                record_hash=record_hash,
                url=url,
                fetch_method="httpx",
                stage=stage,
                result="downloaded_pdf",
                http_status=http_status,
                content_type=content_type,
                resolved_url=resolved_url,
                duration_ms=duration_ms,
                notes=f"attempt={attempt}",
            )
            return body, resolved_url, http_status, content_type, "httpx"
        log_url_fetch(
            db,
            record_hash=record_hash,
            url=url,
            fetch_method="httpx",
            stage=stage,
            result="not_pdf",
            http_status=result["http_status"],
            content_type=result["content_type"],
            resolved_url=result["resolved_url"],
            duration_ms=duration_ms,
            notes=f"attempt={attempt}",
        )

    started_at = time.perf_counter()
    try:
        browser_result = _try_download_pdf_browser(url, headless=not args.show_browser)
    except Exception as exc:  # noqa: BLE001
        duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
        log_url_fetch(
            db,
            record_hash=record_hash,
            url=url,
            fetch_method="browser",
            stage=stage,
            result="exception",
            http_status=None,
            content_type=None,
            resolved_url=None,
            duration_ms=duration_ms,
            notes=str(exc),
        )
        return None
    duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
    if browser_result["result"] == "downloaded_pdf":
        body = browser_result["body"]
        resolved_url = browser_result["resolved_url"]
        http_status = browser_result["http_status"]
        content_type = browser_result["content_type"]
        log_url_fetch(
            db,
            record_hash=record_hash,
            url=url,
            fetch_method="browser",
            stage=stage,
            result="downloaded_pdf",
            http_status=http_status,
            content_type=content_type,
            resolved_url=resolved_url,
            duration_ms=duration_ms,
            notes=None,
        )
        return body, resolved_url, http_status, content_type, "browser"

    log_url_fetch(
        db,
        record_hash=record_hash,
        url=url,
        fetch_method="browser",
        stage=stage,
        result=browser_result["result"],
        http_status=browser_result["http_status"],
        content_type=browser_result["content_type"],
        resolved_url=browser_result["resolved_url"],
        duration_ms=duration_ms,
        notes="Browser fallback did not produce a PDF.",
    )
    return None


def discover_pdf_links(base_url: str, html_text: str) -> list[str]:
    soup = BeautifulSoup(html_text, "html.parser")
    candidates: list[str] = []

    def add_candidate(raw_url: str | None) -> None:
        if not raw_url:
            return
        absolute = urljoin(base_url, raw_url)
        if absolute not in candidates:
            candidates.append(absolute)

    for tag in soup.select("meta[name='citation_pdf_url'], link[type='application/pdf']"):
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


def render_html_to_pdf(url: str, output_path: Path, *, headless: bool) -> tuple[str, str | None]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        context = browser.new_context(
            user_agent=DEFAULT_HTTP_HEADERS["User-Agent"],
            locale=BROWSER_LOCALE,
            timezone_id=BROWSER_TIMEZONE,
            viewport={"width": BROWSER_VIEWPORT_WIDTH, "height": BROWSER_VIEWPORT_HEIGHT},
            java_script_enabled=True,
            extra_http_headers={"Accept-Language": DEFAULT_HTTP_HEADERS["Accept-Language"]},
        )
        context.add_init_script(PLAYWRIGHT_STEALTH_JS)
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=BROWSER_GOTO_TIMEOUT_MS)
        try:
            page.wait_for_load_state("networkidle", timeout=BROWSER_NETWORK_IDLE_TIMEOUT_MS)
        except Exception:  # noqa: BLE001
            LOGGER.info("Timed out waiting for network idle while rendering %s", url)
        page.emulate_media(media="screen")
        ensure_parent(output_path)
        page.pdf(path=str(output_path), print_background=True, format="Letter")
        final_url = page.url
        title = page.title()
        context.close()
        browser.close()
        return final_url, title


def resolve_google_search_results(client: httpx.Client, query: str) -> list[dict[str, str]]:
    config = get_google_search_config()
    if not config:
        raise RuntimeError("Google Custom Search credentials are not configured")

    api_key, cx = config
    response = client.get(
        "https://www.googleapis.com/customsearch/v1",
        params={"key": api_key, "cx": cx, "q": f"{query} filetype:pdf", "num": GOOGLE_SEARCH_RESULTS_PER_PAGE},
        headers={"Accept": "application/json"},
        follow_redirects=True,
    )
    response.raise_for_status()
    payload = response.json()
    items = payload.get("items", []) or []
    results: list[dict[str, str]] = []
    for item in items:
        link = item.get("link")
        if not link:
            continue
        parsed = urlparse(link)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            continue
        results.append({"url": link, "title": item.get("title", ""), "snippet": item.get("snippet", "")})
    return results


def build_candidate_urls(record: Any, working_url: str) -> list[str]:
    candidates = [working_url]
    match = ARXIV_ID_RE.search(working_url)
    if working_url.startswith("https://arxiv.org/abs/") and match:
        candidates.insert(0, f"https://arxiv.org/pdf/{match.group(1)}.pdf")
    match = ARXIV_ID_RE.search(record["bibliographic_block"])
    if match:
        arxiv_pdf = f"https://arxiv.org/pdf/{match.group(1)}.pdf"
        if arxiv_pdf not in candidates:
            candidates.insert(0, arxiv_pdf)
    return candidates


def link_and_process_document(
    db: Database,
    *,
    record_hash: str,
    document: StoredDocument,
    discovered_via: str,
    source_url: str | None,
    resolved_url: str | None,
    search_rank: int | None,
    notes: str | None,
    args: argparse.Namespace,
) -> None:
    db.link_reference_to_document(
        record_hash=record_hash,
        sha256=document.sha256,
        discovered_via=discovered_via,
        source_url=source_url,
        resolved_url=resolved_url,
        search_rank=search_rank,
        notes=notes,
        now_iso=utc_now_iso(),
    )
    analyze_stored_document(
        db,
        sha256=document.sha256,
        force=args.force,
        always_use_ai=args.always_use_ai,
        model=args.model,
        args=args,
    )


def process_direct_reference_record(db: Database, record: Any, args: argparse.Namespace) -> None:
    source_url = record["source_url"]
    if not source_url:
        db.insert_download_attempt(
            record_hash=record["record_hash"],
            attempted_url=None,
            stage="direct",
            status="failed",
            failure_type="missing_url",
            http_status=None,
            content_type=None,
            notes="No source URL available.",
            debug_payload=None,
            now_iso=utc_now_iso(),
        )
        db.mark_reference_failure(record["record_hash"], "missing_url", utc_now_iso())
        return

    with httpx.Client(timeout=args.timeout, follow_redirects=True) as client:
        for candidate_url in build_candidate_urls(record, source_url):
            result = fetch_pdf_with_fallback(
                db,
                record_hash=record["record_hash"],
                client=client,
                url=candidate_url,
                stage="direct_pdf",
                args=args,
            )
            if result is None:
                db.insert_download_attempt(
                    record_hash=record["record_hash"],
                    attempted_url=candidate_url,
                    stage="direct_pdf",
                    status="failed",
                    failure_type="pdf_download_failed",
                    http_status=None,
                    content_type=None,
                    notes="httpx failed twice and browser fallback did not produce a PDF.",
                    debug_payload=None,
                    now_iso=utc_now_iso(),
                )
                continue
            pdf_bytes, resolved_url, http_status, content_type, fetch_method = result
            document = normalize_downloaded_bytes(
                db,
                payload=pdf_bytes,
                downloads_dir=args.downloads_dir,
                first_source_url=resolved_url,
                ingest_source="download",
                original_filename=Path(urlparse(resolved_url).path).name or None,
            )
            db.insert_download_attempt(
                record_hash=record["record_hash"],
                attempted_url=candidate_url,
                stage="direct_pdf",
                status="downloaded_pdf",
                failure_type="none",
                http_status=http_status,
                content_type=content_type,
                notes=f"Stored as {document.sha256}.pdf",
                debug_payload={"resolved_url": resolved_url, "fetch_method": fetch_method},
                now_iso=utc_now_iso(),
            )
            link_and_process_document(
                db,
                record_hash=record["record_hash"],
                document=document,
                discovered_via="direct_pdf",
                source_url=source_url,
                resolved_url=resolved_url,
                search_rank=None,
                notes=None,
                args=args,
            )
            return

        try:
            started_at = time.perf_counter()
            response = client.get(source_url, headers=DEFAULT_HTTP_HEADERS, follow_redirects=True)
            response.raise_for_status()
            log_url_fetch(
                db,
                record_hash=record["record_hash"],
                url=source_url,
                fetch_method="httpx",
                stage="landing_page",
                result="fetched_html",
                http_status=response.status_code,
                content_type=response.headers.get("content-type"),
                resolved_url=str(response.url),
                duration_ms=round((time.perf_counter() - started_at) * 1000, 1),
                notes=None,
            )
        except Exception as exc:  # noqa: BLE001
            duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
            http_status, content_type, resolved_url = _extract_http_error_details(exc)
            log_url_fetch(
                db,
                record_hash=record["record_hash"],
                url=source_url,
                fetch_method="httpx",
                stage="landing_page",
                result="exception",
                http_status=http_status,
                content_type=content_type,
                resolved_url=resolved_url or None,
                duration_ms=duration_ms,
                notes=str(exc),
            )
            db.insert_download_attempt(
                record_hash=record["record_hash"],
                attempted_url=source_url,
                stage="landing_page",
                status="failed",
                failure_type="http_error",
                http_status=None,
                content_type=None,
                notes=str(exc),
                debug_payload=None,
                now_iso=utc_now_iso(),
            )
            db.mark_reference_failure(record["record_hash"], "http_error", utc_now_iso())
            return

        discovered_links = discover_pdf_links(str(response.url), response.text)
        for link in discovered_links:
            result = fetch_pdf_with_fallback(
                db,
                record_hash=record["record_hash"],
                client=client,
                url=link,
                stage="landing_page_pdf",
                args=args,
            )
            if result is None:
                db.insert_download_attempt(
                    record_hash=record["record_hash"],
                    attempted_url=link,
                    stage="landing_page_pdf",
                    status="failed",
                    failure_type="pdf_download_failed",
                    http_status=None,
                    content_type=None,
                    notes="httpx failed twice and browser fallback did not produce a PDF.",
                    debug_payload={"landing_page_url": str(response.url)},
                    now_iso=utc_now_iso(),
                )
                continue
            pdf_bytes, resolved_url, http_status, content_type, fetch_method = result
            document = normalize_downloaded_bytes(
                db,
                payload=pdf_bytes,
                downloads_dir=args.downloads_dir,
                first_source_url=resolved_url,
                ingest_source="download",
                original_filename=Path(urlparse(resolved_url).path).name or None,
            )
            db.insert_download_attempt(
                record_hash=record["record_hash"],
                attempted_url=link,
                stage="landing_page_pdf",
                status="downloaded_pdf",
                failure_type="none",
                http_status=http_status,
                content_type=content_type,
                notes=f"Stored as {document.sha256}.pdf",
                debug_payload={
                    "landing_page_url": str(response.url),
                    "resolved_url": resolved_url,
                    "fetch_method": fetch_method,
                },
                now_iso=utc_now_iso(),
            )
            link_and_process_document(
                db,
                record_hash=record["record_hash"],
                document=document,
                discovered_via="landing_page_pdf",
                source_url=source_url,
                resolved_url=resolved_url,
                search_rank=None,
                notes=f"Discovered from {response.url}",
                args=args,
            )
            return

        rendered_path = args.downloads_dir / f"{record['record_hash']}__rendered.pdf"
        try:
            final_url, page_title = render_html_to_pdf(
                str(response.url),
                rendered_path,
                headless=not args.show_browser,
            )
            document = ingest_existing_pdf_file(
                db,
                path=rendered_path,
                downloads_dir=args.downloads_dir,
                ingest_source="rendered_html",
            )
            db.insert_download_attempt(
                record_hash=record["record_hash"],
                attempted_url=source_url,
                stage="render_html",
                status="rendered_html",
                failure_type="none",
                http_status=response.status_code,
                content_type="application/pdf",
                notes=page_title or "Rendered landing page to PDF.",
                debug_payload={"final_url": final_url},
                now_iso=utc_now_iso(),
            )
            link_and_process_document(
                db,
                record_hash=record["record_hash"],
                document=document,
                discovered_via="rendered_html",
                source_url=source_url,
                resolved_url=final_url,
                search_rank=None,
                notes=page_title,
                args=args,
            )
        except Exception as exc:  # noqa: BLE001
            if rendered_path.exists():
                rendered_path.unlink()
            db.insert_download_attempt(
                record_hash=record["record_hash"],
                attempted_url=source_url,
                stage="render_html",
                status="failed",
                failure_type="render_failed",
                http_status=response.status_code,
                content_type=response.headers.get("content-type"),
                notes=str(exc),
                debug_payload=None,
                now_iso=utc_now_iso(),
            )
            db.mark_reference_failure(record["record_hash"], "render_failed", utc_now_iso())


def process_search_reference_record(db: Database, record: Any, args: argparse.Namespace) -> None:
    query = record["search_query"] or record["title"] or record["bibliographic_block"]
    with httpx.Client(timeout=args.timeout, follow_redirects=True) as client:
        try:
            search_results = resolve_google_search_results(client, query)
        except Exception as exc:  # noqa: BLE001
            db.insert_download_attempt(
                record_hash=record["record_hash"],
                attempted_url=build_search_url(query),
                stage="google_search",
                status="failed",
                failure_type="google_search_failed",
                http_status=None,
                content_type=None,
                notes=str(exc),
                debug_payload={"query": query},
                now_iso=utc_now_iso(),
            )
            db.mark_reference_failure(record["record_hash"], "google_search_failed", utc_now_iso())
            return

        downloaded_any = False
        first_result_url = search_results[0]["url"] if search_results else None
        for index, item in enumerate(search_results, start=1):
            result = fetch_pdf_with_fallback(
                db,
                record_hash=record["record_hash"],
                client=client,
                url=item["url"],
                stage="google_search_pdf",
                args=args,
            )
            if result is None:
                db.insert_download_attempt(
                    record_hash=record["record_hash"],
                    attempted_url=item["url"],
                    stage="google_search_pdf",
                    status="failed",
                    failure_type="pdf_download_failed",
                    http_status=None,
                    content_type=None,
                    notes="httpx failed twice and browser fallback did not produce a PDF.",
                    debug_payload={"search_rank": index},
                    now_iso=utc_now_iso(),
                )
                continue
            pdf_bytes, resolved_url, http_status, content_type, fetch_method = result
            downloaded_any = True
            document = normalize_downloaded_bytes(
                db,
                payload=pdf_bytes,
                downloads_dir=args.downloads_dir,
                first_source_url=resolved_url,
                ingest_source="download",
                original_filename=Path(urlparse(resolved_url).path).name or None,
            )
            db.insert_download_attempt(
                record_hash=record["record_hash"],
                attempted_url=item["url"],
                stage="google_search_pdf",
                status="downloaded_pdf",
                failure_type="none",
                http_status=http_status,
                content_type=content_type,
                notes=f"Stored as {document.sha256}.pdf",
                debug_payload={"search_rank": index, "resolved_url": resolved_url, "fetch_method": fetch_method},
                now_iso=utc_now_iso(),
            )
            link_and_process_document(
                db,
                record_hash=record["record_hash"],
                document=document,
                discovered_via="google_search_pdf",
                source_url=item["url"],
                resolved_url=resolved_url,
                search_rank=index,
                notes=item["title"] or item["snippet"],
                args=args,
            )

        if downloaded_any:
            return

        if not first_result_url:
            db.insert_download_attempt(
                record_hash=record["record_hash"],
                attempted_url=build_search_url(query),
                stage="google_search",
                status="failed",
                failure_type="google_search_no_result",
                http_status=None,
                content_type=None,
                notes="Google search returned no usable first-page results.",
                debug_payload={"query": query},
                now_iso=utc_now_iso(),
            )
            db.mark_reference_failure(record["record_hash"], "google_search_no_result", utc_now_iso())
            return

        try:
            started_at = time.perf_counter()
            response = client.get(first_result_url, headers=DEFAULT_HTTP_HEADERS, follow_redirects=True)
            response.raise_for_status()
            log_url_fetch(
                db,
                record_hash=record["record_hash"],
                url=first_result_url,
                fetch_method="httpx",
                stage="google_first_result_page",
                result="fetched_html",
                http_status=response.status_code,
                content_type=response.headers.get("content-type"),
                resolved_url=str(response.url),
                duration_ms=round((time.perf_counter() - started_at) * 1000, 1),
                notes=None,
            )
        except Exception as exc:  # noqa: BLE001
            duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
            http_status, content_type, resolved_url = _extract_http_error_details(exc)
            log_url_fetch(
                db,
                record_hash=record["record_hash"],
                url=first_result_url,
                fetch_method="httpx",
                stage="google_first_result_page",
                result="exception",
                http_status=http_status,
                content_type=content_type,
                resolved_url=resolved_url or None,
                duration_ms=duration_ms,
                notes=str(exc),
            )
            db.insert_download_attempt(
                record_hash=record["record_hash"],
                attempted_url=first_result_url,
                stage="google_first_result_page",
                status="failed",
                failure_type="http_error",
                http_status=None,
                content_type=None,
                notes=str(exc),
                debug_payload={"query": query},
                now_iso=utc_now_iso(),
            )
            db.mark_reference_failure(record["record_hash"], "http_error", utc_now_iso())
            return

        linked_download = False
        for link in discover_pdf_links(str(response.url), response.text):
            result = fetch_pdf_with_fallback(
                db,
                record_hash=record["record_hash"],
                client=client,
                url=link,
                stage="google_first_page_pdf",
                args=args,
            )
            if result is None:
                db.insert_download_attempt(
                    record_hash=record["record_hash"],
                    attempted_url=link,
                    stage="google_first_page_pdf",
                    status="failed",
                    failure_type="pdf_download_failed",
                    http_status=None,
                    content_type=None,
                    notes="httpx failed twice and browser fallback did not produce a PDF.",
                    debug_payload={"landing_page_url": str(response.url)},
                    now_iso=utc_now_iso(),
                )
                continue
            pdf_bytes, resolved_url, http_status, content_type, fetch_method = result
            linked_download = True
            document = normalize_downloaded_bytes(
                db,
                payload=pdf_bytes,
                downloads_dir=args.downloads_dir,
                first_source_url=resolved_url,
                ingest_source="download",
                original_filename=Path(urlparse(resolved_url).path).name or None,
            )
            db.insert_download_attempt(
                record_hash=record["record_hash"],
                attempted_url=link,
                stage="google_first_page_pdf",
                status="downloaded_pdf",
                failure_type="none",
                http_status=http_status,
                content_type=content_type,
                notes=f"Stored as {document.sha256}.pdf",
                debug_payload={
                    "landing_page_url": str(response.url),
                    "resolved_url": resolved_url,
                    "fetch_method": fetch_method,
                },
                now_iso=utc_now_iso(),
            )
            link_and_process_document(
                db,
                record_hash=record["record_hash"],
                document=document,
                discovered_via="google_first_page_pdf",
                source_url=first_result_url,
                resolved_url=resolved_url,
                search_rank=1,
                notes=f"Found on {response.url}",
                args=args,
            )
        if linked_download:
            return

        db.insert_download_attempt(
            record_hash=record["record_hash"],
            attempted_url=first_result_url,
            stage="google_first_page_pdf",
            status="failed",
            failure_type="google_search_no_pdf",
            http_status=response.status_code,
            content_type=response.headers.get("content-type"),
            notes="No downloadable PDFs were found in the first results page or its first landing page.",
            debug_payload={"query": query, "first_result_url": first_result_url},
            now_iso=utc_now_iso(),
        )
        db.mark_reference_failure(record["record_hash"], "google_search_no_pdf", utc_now_iso())


def process_reference_record(db_path: Path, record_hash: str, args: argparse.Namespace) -> None:
    db = Database(db_path)
    try:
        row = db.fetch_reference_record(record_hash)
        if row is None:
            return
        LOGGER.info("Processing reference %s: %s", record_hash, row["title"] or row["search_query"] or row["record_hash"])
        parsed_url = urlparse(row["source_url"] or "")
        is_search_record = row["source_url_kind"] == "search" or parsed_url.netloc.endswith("duckduckgo.com")
        if is_search_record:
            process_search_reference_record(db, row, args)
        else:
            process_direct_reference_record(db, row, args)
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Worker failed for %s", record_hash)
        db.insert_download_attempt(
            record_hash=record_hash,
            attempted_url=None,
            stage="worker",
            status="failed",
            failure_type="worker_exception",
            http_status=None,
            content_type=None,
            notes=str(exc),
            debug_payload={"thread": threading.current_thread().name},
            now_iso=utc_now_iso(),
        )
        db.mark_reference_failure(record_hash, "worker_exception", utc_now_iso())
    finally:
        db.close()


def process_document_sha256(db_path: Path, sha256: str, args: argparse.Namespace) -> None:
    db = Database(db_path)
    try:
        if db.document_has_processing(sha256) and not args.force:
            return
        LOGGER.info("Analyzing document %s on thread=%s", sha256, current_thread_label())
        analyze_stored_document(
            db,
            sha256=sha256,
            force=args.force,
            always_use_ai=args.always_use_ai,
            model=args.model,
            args=args,
        )
    finally:
        db.close()


def match_manual_pdf_to_records(db: Database, filename: str) -> list[str]:
    stem = Path(filename).stem
    record_hashes = RECORD_HASH_RE.findall(stem)
    if record_hashes:
        return record_hashes

    filename_tokens = tokenize(stem)
    if not filename_tokens:
        return []

    candidates = db.get_reference_candidates_for_manual_match()
    scored: list[tuple[int, str]] = []
    for row in candidates:
        haystack = " ".join(
            [
                row["title"] or "",
                row["search_query"] or "",
                row["bibliographic_block"] or "",
            ]
        )
        overlap = filename_tokens & tokenize(haystack)
        score = len(overlap)
        if score:
            scored.append((score, row["record_hash"]))
    scored.sort(reverse=True)
    if not scored:
        return []
    top_score = scored[0][0]
    if top_score < MANUAL_MATCH_MIN_OVERLAP:
        return []
    winners = [record_hash for score, record_hash in scored if score == top_score]
    return winners[:MANUAL_MATCH_MAX_RECORDS]


def scan_downloads_dir(db: Database, args: argparse.Namespace) -> None:
    args.downloads_dir.mkdir(parents=True, exist_ok=True)
    pending_analysis: list[str] = []
    seen_sha256: set[str] = set()
    skipped_cached = 0
    for pdf_path in sorted(args.downloads_dir.glob("*.pdf")):
        if HASH_PDF_RE.match(pdf_path.name):
            document = ingest_existing_pdf_file(
                db,
                path=pdf_path,
                downloads_dir=args.downloads_dir,
                ingest_source="existing_download",
            )
            if document.sha256 not in seen_sha256:
                seen_sha256.add(document.sha256)
                if not args.force and db.document_has_processing(document.sha256):
                    skipped_cached += 1
                else:
                    pending_analysis.append(document.sha256)
            continue

        document = ingest_existing_pdf_file(
            db,
            path=pdf_path,
            downloads_dir=args.downloads_dir,
            ingest_source="manual_import",
        )
        matched_record_hashes = match_manual_pdf_to_records(db, pdf_path.name)
        for record_hash in matched_record_hashes:
            db.link_reference_to_document(
                record_hash=record_hash,
                sha256=document.sha256,
                discovered_via="manual_file",
                source_url=None,
                resolved_url=None,
                search_rank=None,
                notes=f"Matched manual filename {pdf_path.name}",
                now_iso=utc_now_iso(),
            )
        if document.sha256 not in seen_sha256:
            seen_sha256.add(document.sha256)
            if not args.force and db.document_has_processing(document.sha256):
                skipped_cached += 1
            else:
                pending_analysis.append(document.sha256)
        write_debug_json(
            args,
            "manual_imports",
            document.sha256,
            {"original_filename": pdf_path.name, "matched_record_hashes": matched_record_hashes},
        )

    if skipped_cached:
        LOGGER.info("Skipped %s downloaded PDFs already fully processed in the database", skipped_cached)
    if pending_analysis:
        LOGGER.info("Analyzing %s downloaded PDFs with %s worker(s)", len(pending_analysis), args.workers)
        executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=args.workers,
            thread_name_prefix=WORKER_THREAD_NAME_PREFIX,
        )
        interrupted = False
        try:
            futures = [
                executor.submit(process_document_sha256, args.database, sha256, args)
                for sha256 in pending_analysis
            ]
            wait_for_futures(executor, futures, label="analyzing downloaded PDFs")
        except KeyboardInterrupt:
            interrupted = True
            raise
        finally:
            executor.shutdown(wait=not interrupted, cancel_futures=interrupted)


def reconcile_missing_downloads(db: Database) -> int:
    removed = 0
    for row in db.all_documents():
        storage_path = Path(row["storage_path"])
        if storage_path.exists():
            continue
        LOGGER.info("Removing stale document state for missing file %s", storage_path)
        db.delete_document(row["sha256"])
        removed += 1
    if removed:
        db.refresh_reference_resolution_states(utc_now_iso())
    return removed


def ingest_chat_export(db: Database, chat_file: Path) -> int:
    records = extract_records_from_path(chat_file)
    now_iso = utc_now_iso()
    for record in records:
        db.upsert_reference_record(record, now_iso)
    return len(records)


def write_reports(db: Database, args: argparse.Namespace) -> None:
    generate_manual_fetch_html(db, args.manual_dir / "README_manual_fetches.html")
    generate_report(db, args.report_dir)
    LOGGER.info("Regenerated manual fetch queue and reports.")


def wait_for_futures(
    executor: concurrent.futures.ThreadPoolExecutor,
    futures: list[concurrent.futures.Future[None]],
    *,
    label: str,
) -> None:
    try:
        for future in concurrent.futures.as_completed(futures):
            future.result()
    except KeyboardInterrupt:
        LOGGER.warning("Keyboard interrupt while %s; cancelling pending work.", label)
        for future in futures:
            future.cancel()
        executor.shutdown(wait=False, cancel_futures=True)
        raise


def hard_exit_after_interrupt(db: Database, args: argparse.Namespace, *, exit_code: int) -> None:
    manual_report = args.manual_dir / "README_manual_fetches.html"
    html_report = args.report_dir / "report.html"
    xlsx_report = args.report_dir / "report.xlsx"
    try:
        write_reports(db, args)
    finally:
        db.close()
    message = (
        "Keyboard interrupt: generated output files: "
        f"{manual_report}, {html_report}, {xlsx_report}"
    )
    LOGGER.warning(message)
    print(message, flush=True)
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    finally:
        logging.shutdown()
    os._exit(exit_code)


def main() -> int:
    args = parse_args()
    configure_logging(args.log_file, verbose=args.verbose)
    if args.no_gemini:
        LOGGER.info("Running with --no-gemini: no new Gemini requests will be made; only local/PDF/SQLite data will be used.")
        if args.always_use_ai:
            LOGGER.warning("--always-use-ai was provided with --no-gemini; Gemini calls are disabled, so only cached or PDF metadata will be used.")
    else:
        require_gemini_api_key()

    db = Database(args.database)
    db.init_schema()
    interrupted = False
    exit_code = 0
    try:
        extracted_count = ingest_chat_export(db, args.chat_file)
        LOGGER.info("Loaded %s reference records from %s", extracted_count, args.chat_file)

        removed_documents = reconcile_missing_downloads(db)
        if removed_documents:
            LOGGER.info("Removed %s stale document record(s) whose PDF files were missing on disk", removed_documents)

        scan_downloads_dir(db, args)

        unresolved_rows = db.get_unresolved_reference_records(limit=args.limit)
        LOGGER.info("Found %s unresolved reference records", len(unresolved_rows))
        if unresolved_rows:
            executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=args.workers,
                thread_name_prefix=WORKER_THREAD_NAME_PREFIX,
            )
            try:
                futures = [executor.submit(process_reference_record, args.database, row["record_hash"], args) for row in unresolved_rows]
                wait_for_futures(executor, futures, label="processing unresolved references")
            except KeyboardInterrupt:
                interrupted = True
                raise
            finally:
                executor.shutdown(wait=not interrupted, cancel_futures=interrupted)
    except KeyboardInterrupt:
        interrupted = True
        LOGGER.warning("Keyboard interrupt received; writing reports from current database state and exiting immediately.")
        hard_exit_after_interrupt(db, args, exit_code=130)
    finally:
        if not interrupted:
            try:
                write_reports(db, args)
            finally:
                db.close()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
