# Initial Two-Stage Design

This document describes the initial two-stage design for the project.

For the current architecture, see:

- `docs/system_design_v2.md`
- `docs/theory_of_design.md`

## Overview

The initial design defines a two-stage Python workflow, managed with `uv`, that:

1. reads `chat.json` from the source export format
2. extracts article-like references into an intermediate `.jsonl` file
3. downloads a PDF for each reference when possible
4. renders a landing page to PDF when a direct PDF is not available

## Input Format

The input file is a JSON export object with:

- `metadata`
- `messages`, a list of objects containing at least:
  - `role`
  - `say`

References appear inside `Response` messages as free-form text. In the observed export, references appear in several patterns:

- bibliography-style blocks
- numbered tables
- short citations followed by a URL on the next line
- repeated `References` sections

The extractor treats journal articles, reports, theses, news items, whitepapers, and publisher landing pages as valid references.

## Outputs

Default output paths:

- `output/articles.jsonl`
- `downloads/`
- `logs/`

## Intermediate Record Schema

The intermediate `.jsonl` file contains one Pydantic-validated JSON object per line.

Record fields:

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

- `bibliographic_block` preserves the source citation text exactly as it appears in the export.
- `raw_context` stores nearby source text so extraction quality can be reviewed later.
- `record_hash` supports duplicate suppression and stable tracking across runs.

## Extraction Rules

The parser scans `Response` messages and identifies article candidates by looking for:

- explicit URLs on their own line
- DOI URLs
- bibliography-style lines with year patterns such as `(2025)` or `(2026)`
- nearby title-like text blocks preceding a URL

Extraction behavior:

- One URL becomes one article record.
- If the source lists the same title with two different URLs, the parser emits two records before duplicate suppression.
- Duplicate suppression uses normalized title, year, and URL host or path heuristics.
- If the same item appears repeatedly in the export, only one final record remains in the `.jsonl`.

## Search Terms

`likely_search_terms` is derived from nearby source text rather than from a reformatted citation.

Approach:

- capture a local text window around the bibliographic block
- extract salient words and short phrases from that window
- remove obvious stop words and boilerplate headings
- keep the result lightweight and explainable

This field supports later cleanup or re-search. It is not a canonical keyword set.

## Title, Author, and Year Extraction

The parser attempts to derive:

- `title`
- `year`
- `authors`
- `first_author_last_name`

These fields are best-effort and prefer the citation block itself.

If a component is missing:

- keep the field as `null`
- do not invent authors or years

## Download Strategy

The download stage reads the `.jsonl` and processes each record in order.

Preferred strategy:

1. Try the record URL directly as a PDF download.
2. If the URL is not a PDF, load it as a standard web page.
3. Search the page for an obvious PDF target.
4. If no direct PDF is available, render the landing page to PDF with Playwright and Chromium.

## Browser Behavior

The HTML fallback uses Playwright with Chromium.

Browser behavior:

- realistic user agent
- typical desktop viewport
- cookie acceptance only when needed for access
- wait for network idle plus a short content stabilization delay
- print the final rendered page to PDF

## Output Naming

Saved PDF filenames use:

- `YEAR_Author_Title.pdf`

Normalization rules:

- sanitize to filesystem-safe ASCII
- use the first author last name when available
- omit missing components rather than inserting placeholders
- collapse repeated separators
- truncate very long titles to avoid path problems

Examples:

- `2025_Dallaire-Demers_Brace-for-impact-ECDLP-challenges-for-quantum-cryptanalysis.pdf`
- `2026_Securing-Elliptic-Curve-Cryptocurrencies-against-Quantum-Vulnerabilities.pdf`

If a page is rendered from HTML instead of downloaded as a native PDF, the same naming convention applies.

## Metadata Preservation

When a direct PDF is not found and a landing page is rendered instead, the downloader preserves enough metadata to revisit the source later.

Captured metadata includes:

- original URL
- final resolved URL
- whether the file was downloaded or rendered
- any discovered PDF URL candidate
- page title at time of capture
- download notes on failures or ambiguity

## Duplicate Suppression

References may repeat across messages. Duplicate suppression follows this precedence:

1. exact same normalized URL
2. same normalized title and year
3. same bibliographic block after normalization

When duplicates collapse, the first well-formed record is retained.

## Command

```bash
uv run python main.py
```

Likely optional flags:

- `--limit`
- `--force`
- `--timeout`
- `--headless`
- `--show-browser`
- `--log-level`

## Logging

Both stages should log enough detail to understand failures without stopping the entire run.

Expected behavior:

- skip bad records and continue
- report totals for extracted, deduplicated, downloaded, rendered, and failed items
- keep failure details concise and actionable

## Non-Goals

The system does not attempt to:

- guarantee perfect citation parsing
- infer missing URLs that are absent from the source export
- resolve DOI metadata from external scholarly APIs
- bypass paywalls or authentication barriers
