import os
from pathlib import Path


DEFAULT_CHAT_FILE = Path("chat.json")
DEFAULT_DATABASE_PATH = Path("data/chat_downloader.sqlite3")
DEFAULT_DOWNLOADS_DIR = Path("downloads")
DEFAULT_REPORT_DIR = Path("report")
DEFAULT_MANUAL_DIR = DEFAULT_DOWNLOADS_DIR
DEFAULT_LOG_FILE = Path("logs/main.log")
DEFAULT_DEBUG_DIR = Path("debug")
DEFAULT_EXTRACTED_JSONL_PATH = Path("output/articles.jsonl")
DEFAULT_EXTRACT_LOG_FILE = Path("logs/extract.log")
REPORT_TEMPLATE_NAME = "report.html.jinja"
REPORT_RELEVANT_THINGS_COLSPAN = 4

DEFAULT_HTTP_TIMEOUT_SECONDS = 45.0
DEFAULT_WORKERS = 8
WORKER_THREAD_NAME_PREFIX = "worker"

SQLITE_TIMEOUT_SECONDS = 60.0
SQLITE_JOURNAL_MODE = "WAL"
SQLITE_SYNCHRONOUS = "NORMAL"

DEFAULT_GEMINI_MODEL = os.getenv("CHAT_DOWNLOADER_GEMINI_MODEL", "gemini-3-flash-preview")
GEMINI_MODEL_MAX_RETRIES = 5
GEMINI_RETRY_BACKOFF_BASE_SECONDS = 2
GEMINI_FILE_UPLOAD_MAX_RETRIES = 3
GEMINI_FILE_UPLOAD_RETRY_BACKOFF_SECONDS = 2

PDF_METADATA_MAX_PAGES = 4
PDF_FETCH_HTTP_ATTEMPTS = 2
GOOGLE_SEARCH_RESULTS_PER_PAGE = 10
MANUAL_MATCH_MIN_OVERLAP = 3
MANUAL_MATCH_MAX_RECORDS = 3
MIN_INFERRED_YEAR = 1900
MAX_INFERRED_YEAR = 2100

BROWSER_LOCALE = "en-US"
BROWSER_TIMEZONE = "America/New_York"
BROWSER_VIEWPORT_WIDTH = 1440
BROWSER_VIEWPORT_HEIGHT = 900
BROWSER_GOTO_TIMEOUT_MS = 60_000
BROWSER_NETWORK_IDLE_TIMEOUT_MS = 7_500

DEFAULT_HTTP_HEADERS = {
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

PLAYWRIGHT_STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
Object.defineProperty(navigator, 'platform', { get: () => 'MacIntel' });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
window.chrome = window.chrome || { runtime: {} };
"""
