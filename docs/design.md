# Chat Downloader Design

## Goal

Build a two-stage Python workflow, managed with `uv`, that:

1. Reads [`chat.json`](/Users/simsong/gits/chat_downloader/chat.json) from the Gemini Exporter format.
2. Extracts article-like references into an intermediate `.jsonl` file.
3. Downloads a PDF for each reference when possible.
4. Falls back to rendering the article landing page as a PDF when a direct PDF is not available.

## Source Format Observed

The input file is a Gemini Exporter JSON object with:

- `metadata`
- `messages`, a list of objects containing at least:
  - `role`
  - `say`

The article references appear inside Gemini `Response` messages as free-form text. In the sample export, references appear in several patterns:

- bibliography-style blocks
- numbered tables
- short citations followed by a URL on the next line
- repeated "References" sections

Some listed items are clearly journal articles, while others are whitepapers, reports, theses, news items, or publisher landing pages. Per the design decision, the extractor will treat all of these as valid references.

## Deliverables

The project will produce:

- a parser program that creates an intermediate `.jsonl`
- a downloader program that reads the `.jsonl` and saves PDFs
- project documentation for setup and usage

Planned default output paths:

- `output/articles.jsonl`
- `downloads/`
- `logs/`

## Intermediate Record Schema

The `.jsonl` file will contain one Pydantic-validated JSON object per line.

Planned record fields:

- `source_url: str`
- `bibliographic_block: str`
- `title: str | None`
- `year: int | None`
- `likely_search_terms: list[str]`
- `authors: list[str]`
- `first_author_last_name: str | None`
- `raw_context: str`
- `source_message_index: int`
- `record_hash: str`
- `download_status: str = "pending"`
- `download_notes: str | None = None`
- `saved_pdf_path: str | None = None`
- `rendered_from_html: bool = False`

Notes:

- `bibliographic_block` preserves the Gemini citation text as-is. We will not restyle or normalize it.
- `raw_context` stores nearby Gemini text so a later cleanup step can revisit extraction quality.
- `record_hash` will support duplicate suppression and stable tracking across runs.

## Extraction Rules

The parser will scan Gemini `Response` messages and identify article candidates by looking for:

- explicit URLs on their own line
- DOI URLs
- bibliography-style lines with year patterns like `(2025)` or `(2026)`
- nearby title-like text blocks preceding a URL

Extraction behavior:

- One URL becomes one article record.
- If Gemini lists the same title with two different URLs, the parser will emit two records before duplicate suppression.
- Duplicate suppression will happen on normalized title + year + URL-host/path heuristics.
- If the same item appears repeatedly in the chat, only one final record should remain in the `.jsonl`.

## Search Terms Strategy

`likely_search_terms` will be derived from words near the Gemini output for that reference, not from a newly reformatted citation.

Planned approach:

- capture a local text window around the bibliographic block
- extract salient words and short phrases from that window
- remove obvious stop words and boilerplate headings
- keep the result lightweight and explainable

This field is intended as a later assist for cleanup or re-search, not as a canonical keyword set.

## Title, Author, and Year Extraction

The parser will attempt to derive:

- `title`
- `year`
- `authors`
- `first_author_last_name`

Heuristics will prefer the Gemini citation block itself. Since Gemini output is noisy, these fields are best-effort.

If a component is missing:

- keep the missing field as `null`
- do not invent authors or years

## Download Workflow

The second program will read the `.jsonl` and process each record in order.

Preferred strategy:

1. Try the record URL directly as a PDF download.
2. If the URL is not a PDF, load it as a normal web page.
3. Search the page for a likely PDF target if one is obvious.
4. If no direct PDF is obtainable, render the landing page to PDF with Playwright/Chromium.

## Browser Strategy

The HTML fallback will use Playwright with Chromium.

Planned browser behavior:

- realistic user agent
- typical desktop viewport
- accept cookies when feasible only if needed for access
- wait for network idle plus a short content stabilization delay
- print the final rendered page to PDF

The browser configuration will aim to look like ordinary human browsing, while staying within normal automation tooling.

## Output Naming

Saved PDF filenames will use:

- `YEAR_Author_Title.pdf`

Normalization rules:

- sanitize to filesystem-safe ASCII
- use first author last name when available
- omit missing components rather than inserting placeholders
- collapse repeated separators
- truncate very long titles to avoid path problems

Examples:

- `2025_Dallaire-Demers_Brace-for-impact-ECDLP-challenges-for-quantum-cryptanalysis.pdf`
- `2026_Securing-Elliptic-Curve-Cryptocurrencies-against-Quantum-Vulnerabilities.pdf`

If a page is rendered from HTML instead of downloaded as a native PDF, the same naming convention will be used.

## Metadata Preservation

When a direct PDF is not found and a landing page is rendered instead, the downloader will preserve enough metadata to revisit the source later.

Planned metadata captured in the `.jsonl` update and/or sidecar notes:

- original URL
- final resolved URL
- whether the file was downloaded or rendered
- any discovered PDF URL candidate
- page title at time of capture
- download notes on failures or ambiguity

## Duplicate Suppression

Because Gemini repeats references across messages, duplicates will be suppressed.

Planned precedence:

1. exact same normalized URL
2. same normalized title and year
3. same bibliographic block after normalization

When duplicates collapse, the first well-formed record will be kept.

## CLI Shape

Planned commands:

```bash
uv run python -m chat_downloader.extract chat.json --output output/articles.jsonl
uv run python -m chat_downloader.download output/articles.jsonl --downloads-dir downloads
```

Likely optional flags:

- `--limit`
- `--force`
- `--timeout`
- `--headless/--show-browser`
- `--log-level`

## Logging

Both stages will log enough detail to understand failures without stopping the entire run.

Expected behavior:

- skip bad records and continue
- report totals for extracted, deduplicated, downloaded, rendered, and failed items
- keep failure details concise but actionable

## Non-Goals for First Version

The first version will not attempt to:

- guarantee perfect citation parsing
- infer missing URLs that Gemini never provided
- resolve DOI metadata from external scholarly APIs
- bypass paywalls or authentication barriers

## Implementation Plan After Approval

After approval, implementation will likely include:

1. `pyproject.toml` with `uv`-managed dependencies
2. Pydantic models for intermediate records
3. extraction module for Gemini-export parsing
4. download/render module using `httpx` and Playwright
5. README with setup and command examples

