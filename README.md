# Chat Downloader

This project extracts article-like references from a Gemini chat export and writes them to a Pydantic-backed `.jsonl` file. A second command reads that file, tries to download each record as a PDF, and falls back to rendering the landing page to PDF with Playwright when a direct PDF is not available.

## Reliability First

The implementation is intentionally conservative:

- it prefers keeping partial metadata over inventing confident-but-wrong fields
- it updates the `.jsonl` during download runs so interrupted sessions keep progress
- it saves sidecar metadata for downloaded or rendered files
- it skips records it cannot safely resolve instead of guessing aggressively

## Project Layout

- [`chat.json`](/Users/simsong/gits/chat_downloader/chat.json): Gemini export input
- [`output/articles.jsonl`](/Users/simsong/gits/chat_downloader/output/articles.jsonl): extracted records
- [`downloads/`](/Users/simsong/gits/chat_downloader/downloads): saved PDFs
- [`logs/`](/Users/simsong/gits/chat_downloader/logs): extractor/downloader logs

## Setup

Install dependencies:

```bash
uv sync
```

Install the Chromium browser Playwright uses for HTML-to-PDF fallback:

```bash
uv run python -m playwright install chromium
```

## Extract References

```bash
uv run python -m chat_downloader.extract chat.json --output output/articles.jsonl
```

This reads the Gemini export, extracts article-like references, suppresses duplicates, and writes one JSON object per line.

## Download PDFs

```bash
uv run python -m chat_downloader.download output/articles.jsonl --downloads-dir downloads
```

Behavior:

1. try a direct PDF download
2. inspect the landing page for likely PDF links
3. render the landing page to PDF with Playwright if needed
4. update the input `.jsonl` with status, notes, saved path, and resolved URL

## File Naming

Files are named using:

```text
YEAR_Author_Title.pdf
```

Missing components are omitted rather than replaced with placeholders.

## Notes

- Records without a usable URL are preserved in the `.jsonl` and marked during download as skipped.
- Some Gemini references are only partial citations, so extraction is best-effort.
- The downloader does not attempt to bypass authentication or paywalls.

