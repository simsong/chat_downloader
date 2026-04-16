# Chat Downloader

This project ingests a `chat.json` literature-search export, extracts references,
downloads or renders candidate PDFs, analyzes the PDFs with Gemini, stores state
in SQLite, and regenerates HTML/XLSX reports on every run.

## Setup

Install dependencies:

```bash
uv sync
```

Install the Chromium browser used for browser-assisted fetches and HTML-to-PDF
rendering:

```bash
uv run python -m playwright install chromium
```

Set the required Gemini API key:

```bash
export GEMINI_API_KEY=...
```

If Google Custom Search credentials are available, the pipeline uses them for
search-backed references:

```bash
export GCP_CUSTOM_SEARCH_KEY=...
export GCP_SEARCH_ENGINE_ID=...
```

## Run

Run the full rerunnable pipeline with:

```bash
uv run main
```

Useful options:

```bash
uv run main --workers 8 --timeout 45 --always-use-ai --debug
```

Each run performs these phases:

1. read `chat.json` and refresh extracted reference tables
2. scan `downloads/` for manually added PDFs and ingest any new files
3. process unresolved references and attempt downloads
4. analyze stored PDFs and update metadata, relevance, and Gemini usage
5. regenerate `downloads/README_manual_fetches.html`
6. regenerate `report/report.html` and `report/report.xlsx`

## Project Layout

- `chat.json`: input export
- `downloads/`: canonical downloaded PDFs, stored as `SHA256.pdf`
- `report/`: generated report artifacts and human-friendly cloned filenames
- `data/chat_downloader.sqlite3`: pipeline state
- `logs/main.log`: run log

## Notes

- The pipeline is designed to be rerunnable and idempotent.
- Downloaded PDFs are deduplicated by SHA-256.
- Gemini-backed analysis is required for the current main pipeline.
- The project does not attempt to bypass paywalls or authentication barriers.
