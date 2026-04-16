# System Design

This document describes the target architecture for an iterative workflow that:

1. ingests a source export
2. extracts candidate references
3. downloads and deduplicates PDFs
4. analyzes PDFs immediately
5. stores all state in SQLite
6. regenerates reports on every run

## Goal

Build a single-command workflow, invoked through `uv`, that can be rerun as the resolver improves and as manual downloads are added.

Command:

```bash
uv run python main.py
```

## Design Principles

- SQLite is the system of record.
- Downloaded PDFs are stored by content hash, not by title.
- PDF analysis happens immediately after a new file is acquired.
- Reports are generated from the database, not from filenames.
- Manual intervention is a core part of the workflow.
- Debug JSON files are optional diagnostic artifacts.

## End-to-End Workflow

Each run of `main.py` performs the following phases:

1. Read `chat.json` and update extracted reference tables.
2. Scan `downloads/` for manually added PDFs, ingest any new files, and match
   files to the queries recorded in the database.
3. Process any downloaded PDFs that have not yet been hashed, analyzed, or linked.
4. Search and download PDFs for unresolved reference records.
5. Analyze newly acquired PDFs immediately.
6. Regenerate:
   - `downloads/README_manual_fetches.html`
   - `report/report.html`
   - `report/report.xlsx`

The workflow is intentionally iterative:

- if a CAPTCHA blocks a fetch, the URL appears in the manual HTML file
- if a file is added manually to `downloads/`, the next run ingests it
- if the resolver improves later, the next run can complete more records

## Storage Strategy

### Downloads Directory

Raw acquired PDFs live in:

- `downloads/SHA256.pdf`

This applies to:

- automatically downloaded PDFs
- manually added PDFs after ingestion and normalization

No human-readable naming occurs in `downloads/`.

### Report Directory

Human-readable filenames are created only during report generation in:

- `report/`

On macOS, these should use copy-on-write clones when possible.

Example report filename:

- `2026_NSA_Commercial-National-Security-Algorithm-CNSA-2.0-Roadmap.pdf`

## Database Design

SQLite contains the canonical state for downloads, metadata, provenance, and reporting.

### `documents`

One row per unique PDF, keyed by `sha256`.

Columns:

- `sha256` unique key
- `md5`
- `file_size_bytes`
- `storage_path`
- `page_count`
- `discovered_at`
- `first_source_url`
- `content_type`

### `reference_records`

One row per extracted article or reference candidate from the source export.

Columns:

- extracted citation block
- parsed title, year, and authors from source text
- source URL or search query
- message index
- dedupe key or record hash
- current resolution state

### `reference_record_documents`

Many-to-many join between extracted reference records and unique downloaded PDFs.

This captures:

- which reference record led to which PDF
- which PDFs were found by multiple reference records

### `download_attempts`

One row per acquisition attempt.

Columns:

- record hash
- attempted URL
- stage
- status
- failure type
- HTTP status
- notes
- timestamps

### `document_pdf_metadata`

Metadata read directly from the PDF.

Columns:

- `title_pdf`
- `authors_pdf`
- `year_pdf`
- `document_type_pdf`
- `metadata_raw_json`
- `metadata_quality`

### `document_model_metadata`

Metadata inferred through model-assisted analysis.

Columns:

- `title_ai`
- `authors_ai`
- `year_ai`
- `document_type_ai`
- `organization_ai`
- `author_token_ai`
- `confidence`
- `reasoning_notes`
- prompt and search context
- raw response JSON

### `document_final_metadata`

Final normalized metadata selected by project logic.

Columns:

- `title`
- `authors`
- `year`
- `document_type`
- `author_display`
- `author_filename_token`
- `organization_name`
- `organization_acronym`
- `selection_reason`

### `ai_usage`

Usage and cost tracking for model calls.

Columns:

- model name
- prompt tokens
- output tokens
- total tokens
- estimated input cost
- estimated output cost
- total estimated cost
- pricing snapshot

## Metadata Strategy

The system preserves three metadata layers:

1. citation-derived metadata from the source export
2. PDF-derived metadata from the file itself
3. model-derived metadata

The final selected metadata is stored separately from all three.

Reports and spreadsheets can therefore expose:

- `title`
- `title_pdf`
- `title_ai`

The same pattern applies to author, year, and document type.

## PDF Analysis Pipeline

PDF analysis happens immediately after a new unique file is stored.

### Step 1: Hashing

Compute:

- `sha256`
- `md5`

Use `sha256` as the unique deduplication key.

### Step 2: PDF Metadata Extraction

Read embedded PDF metadata and classify it as:

- useful
- missing
- junk

Junk includes common tool-generated metadata such as:

- `untitled`
- `Microsoft Word`
- empty author or title values

### Step 3: First-Four-Page Extraction

Extract text from the first four pages for model-assisted analysis.

These PDFs are expected to be born-digital, so local text extraction is preferred.

### Step 4: Model-Assisted Metadata Analysis

Send:

- extracted text from the first four pages
- embedded PDF metadata
- the search query or citation context that led to the file

The analysis step returns a structured Pydantic result containing:

- title
- authors
- year
- document type
- organization name when applicable
- confidence
- reasoning notes

### Step 5: Author Token Normalization

A model-assisted normalization step determines:

- whether the source is an organization or an individual
- whether a common organizational acronym should be used
- which token should appear in filenames and reports

Inputs:

- PDF metadata
- extracted text
- model-derived metadata
- citation and search context

### Step 6: Final Metadata Selection

Final metadata is selected by project rules and stored separately from both PDF metadata and model-derived metadata.

In cases of disagreement:

- valid embedded PDF metadata should be preferred when it is specific and credible
- model-derived metadata should be preferred when embedded metadata is missing or clearly low quality
- the final selection should record the basis for the decision

## Search and Download Strategy

Search should prefer provider APIs over anonymous HTML search endpoints.

Primary strategy:

1. Issue a PDF-focused query first.
2. Examine the first results page.
3. Download all PDF results found there.
4. If no direct PDF appears in the result set, fetch the first landing page and inspect its links for PDFs.
5. If that still yields no PDF, stop and classify the failure clearly.

Blocked or manual-only fetches should be reported rather than silently skipped.

## Manual Fetch Queue

When a file cannot be fetched automatically, the program generates:

- `downloads/README_manual_fetches.html`

This document should include:

- one entry per blocked or unresolved source
- the attempted URL
- the associated title or query
- enough context to understand why the file needs manual review

Each link should open in a new tab to support manual review and download.

## Reporting

### `report/report.html`

The final report should show, for each query or extracted reference:

- the original citation or query context
- the PDFs linked to that reference
- final selected metadata
- PDF metadata
- model-derived metadata
- confidence and reasoning notes

It should also include total model usage and estimated cost.

### `report/report.xlsx`

The spreadsheet should include, at minimum:

- `title`
- `title_pdf`
- `title_ai`
- `authors`
- `authors_pdf`
- `authors_ai`
- `year`
- `year_pdf`
- `year_ai`
- `document_type`
- `document_type_pdf`
- `document_type_ai`
- `sha256`
- `md5`
- `confidence`
- `reasoning_notes`

## CLI Surface

Planned flags:

- `--debug`
- `--workers`
- `--limit`
- `--chat-file`
- `--database`
- `--downloads-dir`
- `--report-dir`
- `--manual-dir`
- `--always-use-ai`
- `--model`

When `--debug` is enabled, the program may emit JSON diagnostic artifacts.

These files are write-only diagnostics and are not the system of record.

## Reliability Requirements

- The program must be idempotent across repeated runs.
- Downloaded content must be deduplicated by `sha256`.
- Failed stages must record classifiable failure types.
- Partial progress must remain visible in SQLite.
- Manual downloads must be ingestible on subsequent runs without special handling.
- Model calls need retry and backoff for rate limiting.
- PDF processing should be centralized in `src/chat_downloader/pdf_tools.py`.
