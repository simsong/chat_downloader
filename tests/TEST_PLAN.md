# Test Plan

This project should favor a small number of high-value workflow tests over a
large number of narrow mocked unit tests.

The recommended style is:

- use temporary directories for each test run
- use a real SQLite database
- use real fixture `chat.json` files
- use real fixture PDFs when possible
- invoke the real pipeline entrypoint or top-level workflow functions
- inspect generated database rows and output artifacts
- mock only external network services that are too slow, costly, or unstable

This is best described as an end-to-end integration test strategy.

## Guiding Principles

- Prefer one realistic workflow test over five tiny implementation-detail tests.
- Treat SQLite, file layout, and reporting as part of the public behavior.
- Avoid mocking internal helpers.
- Only fake the network boundary:
  Gemini API, Google Custom Search, and live HTTP/Playwright fetches.
- Keep fixtures small and born-digital so the tests stay fast and deterministic.

## Test Layout

Recommended structure:

```text
tests/
  TEST_PLAN.md
  fixtures/
    chat/
      minimal_chat.json
      duplicate_references_chat.json
      unresolved_chat.json
    pdf/
      relevant_quantum_report.pdf
      irrelevant_policy_report.pdf
      metadata_only_report.pdf
  test_workflow_ingest.py
  test_workflow_reports.py
  test_workflow_reruns.py
  test_workflow_analysis.py
```

Recommended tooling:

- `pytest`
- `tmp_path` for isolated working directories
- `subprocess` or direct `chat_downloader.main.main()` calls for full runs
- light test doubles only at network boundaries

## Gemini Call Coverage

In addition to the workflow tests below, the project should have one direct,
low-cost integration test for each distinct Gemini call exposed by
`pdf_tools.py`.

These are not meant to be heavily mocked. The point is to verify that each
Gemini call:

- accepts the expected minimal input
- returns parseable structured data
- uses the intended schema
- still works against the live API
- stays cheap enough to run intentionally when needed

These tests should use very small born-digital PDFs and very short prompts so
token and upload costs remain low.

Recommended marking:

- mark them as `gemini_live`
- do not run them by default on every local edit
- run them on demand before releases or after changing Gemini-facing code

## Dedicated Gemini Integration Tests

These should live close to the PDF tooling because that is the boundary where
all Gemini interactions are centralized.

Recommended file:

```text
tests/test_pdf_tools_gemini_live.py
```

Recommended fixtures:

- `fixtures/pdf/minimal_relevant.pdf`
  A tiny born-digital PDF with 1-2 short paragraphs describing one or two
  concrete CRQC-relevant actions.

- `fixtures/pdf/minimal_irrelevant.pdf`
  A tiny born-digital PDF that mentions quantum or security in passing but does
  not answer the CRQC question.

- `fixtures/pdf/minimal_metadata.pdf`
  A tiny born-digital PDF with clean embedded metadata so the metadata-extractor
  call has an easy case.

### G1. Metadata Extraction Call

Target:

- `analyze_document_with_model()` in `pdf_tools.py`

Goal:

- verify the metadata extraction Gemini call still returns valid structured
  output for a tiny PDF

Setup:

- extract PDF metadata from `minimal_metadata.pdf`
- provide a minimal `search_context`

Execution:

- call `analyze_document_with_model()` directly

Assertions:

- result is not `None`
- returned object validates as `DocumentAIResult`
- at least one of title/authors/year is populated
- usage payload is present
- Gemini call log entries are returned

### G2. Author Normalization Call

Target:

- `normalize_author_with_model()` in `pdf_tools.py`

Goal:

- verify author normalization works for a tiny hand-constructed candidate set

Setup:

- pass a very small author candidate list
- include one organization case with a likely acronym
- include a simple `search_context`

Execution:

- call `normalize_author_with_model()` directly

Assertions:

- result is not `None`
- returned object validates as `AuthorNormalizationResult`
- `author_display` or `author_filename_token` is populated
- usage payload is present
- Gemini call log entries are returned

### G3. Relevance Analysis Call

Target:

- `analyze_pdf_relevance_with_model()` in `pdf_tools.py`

Goal:

- verify the relevance Gemini call works against a tiny CRQC-relevant PDF

Setup:

- use `minimal_relevant.pdf`
- extract local PDF metadata first
- pass a minimal `search_context`

Execution:

- call `analyze_pdf_relevance_with_model()` directly

Assertions:

- result is not `None`
- returned object validates as `DocumentRelevanceResult`
- `relevance_score` is between 1 and 10
- `responsive` is a boolean
- for the relevant fixture, `relevant_things` is non-empty
- usage payload is present
- Gemini upload handle info is returned
- Gemini call log entries are returned

### G4. Relevance Negative Case

Target:

- `analyze_pdf_relevance_with_model()` in `pdf_tools.py`

Goal:

- verify the relevance call can cleanly return a negative result on a tiny
  off-topic PDF

Setup:

- use `minimal_irrelevant.pdf`

Execution:

- call `analyze_pdf_relevance_with_model()` directly

Assertions:

- result is not `None`
- `responsive` is `False` or `relevant_things` is empty
- output still validates

### G5. Gemini Upload Reuse

Target:

- the upload-reuse path inside `analyze_pdf_relevance_with_model()`

Goal:

- verify that a previously uploaded Gemini file can be reused for a tiny PDF

Setup:

- first call `analyze_pdf_relevance_with_model()` and capture returned
  `gemini_file_name` and `gemini_file_uri`
- run the same call again using those cached values

Execution:

- call the function twice in sequence

Assertions:

- the second call succeeds with cached upload metadata supplied
- the returned upload handle is still valid or refreshed
- the second call does not fail when given previously cached Gemini file info

### G6. PDF-Tools Live Contract Test

Goal:

- verify that all live Gemini entrypoints in `pdf_tools.py` still work together
  with tiny inputs

Execution:

- run:
  - `extract_pdf_metadata()`
  - `analyze_document_with_model()`
  - `normalize_author_with_model()`
  - `analyze_pdf_relevance_with_model()`

Assertions:

- all steps complete without exception
- all returned objects validate
- all usage payloads and Gemini call logs are populated

This is intentionally broader than a unit test. It is a low-cost contract test
for the module that owns the Gemini boundary.

## Fast Tests

These should run on every local check and in CI.

### 1. Ingest Chat Export

Goal:
Verify that `chat.json` is parsed into reference tables correctly.

Setup:

- create a temporary workspace
- copy in `fixtures/chat/minimal_chat.json`
- point the pipeline at a temp SQLite file
- keep `downloads/` empty

Execution:

- run the ingest phase through `main.main()` or `uv run main`

Assertions:

- expected reference rows exist in `reference_records`
- titles and years are extracted for the fixture citations
- duplicate references are suppressed when applicable
- no document rows are created when no PDFs are present

### 2. Duplicate Suppression

Goal:
Verify that repeated references in the chat export collapse to one logical
reference record.

Setup:

- use `fixtures/chat/duplicate_references_chat.json`

Execution:

- run the pipeline ingest step

Assertions:

- repeated citations yield one final row per distinct reference
- references with the same title but different URLs produce separate rows only
  when intended by the extractor rules

### 3. Manual PDF Ingest And Analysis

Goal:
Verify that a manually placed PDF is ingested, hashed, analyzed, and stored.

Setup:

- copy `fixtures/pdf/relevant_quantum_report.pdf` into temp `downloads/`
- create a matching small `chat.json`
- use a fake Gemini boundary that returns stable metadata and relevance results

Execution:

- run the full main pipeline

Assertions:

- the PDF ends up stored as `downloads/SHA256.pdf`
- `documents`, `document_pdf_metadata`, `document_ai_metadata`, and
  `document_final_metadata` all contain rows
- `reference_record_documents` links the document to the extracted reference
- the stored Gemini usage and call logs are populated

### 4. Relevance Filtered Report

Goal:
Verify that only relevant PDFs appear in the final report.

Setup:

- provide one relevant fixture PDF
- provide one irrelevant fixture PDF
- return relevance data indicating only one has `relevant_things`

Execution:

- run the full pipeline

Assertions:

- `report/report.html` exists
- `report/report.xlsx` exists
- only the relevant PDF appears in the document table
- the irrelevant PDF remains in the database but is omitted from the final report

### 5. Manual Fetch Queue

Goal:
Verify that unresolved or failed downloads appear in
`downloads/README_manual_fetches.html`.

Setup:

- seed the database with unresolved references or failed download attempts
- do not provide a successful document

Execution:

- run the report-generation portion of the pipeline

Assertions:

- `downloads/README_manual_fetches.html` is created
- expected failed URLs are listed as clickable links
- references already resolved to a stored PDF do not appear

### 6. Rerun Idempotency

Goal:
Verify that running the same workspace twice does not create duplicate state.

Setup:

- use one chat fixture and one manually provided PDF

Execution:

- run the full pipeline twice against the same temp workspace

Assertions:

- `documents` still contains one row per unique SHA-256
- `reference_record_documents` does not accumulate duplicate links
- report generation is stable across reruns
- the second run does not create additional stored PDFs

### 7. Missing File Reconciliation

Goal:
Verify that stale database rows are removed when the corresponding PDF is
missing on disk.

Setup:

- seed SQLite with a `documents` row pointing to a missing file
- link it to a reference

Execution:

- run the full pipeline

Assertions:

- the stale document row is removed
- the linked reference is returned to unresolved state
- the manual queue/report reflects the unresolved document correctly

## Medium Tests

These still run locally, but they may be a bit slower because they exercise more
of the pipeline.

### 8. Human-Named Manual PDF Matching

Goal:
Verify that a manually downloaded PDF with a human filename can be matched back
to likely references.

Setup:

- place a manually named PDF in `downloads/`, not SHA-based
- use a chat fixture whose extracted references share strong token overlap

Execution:

- run the full pipeline

Assertions:

- the manual PDF is renamed into SHA-based storage
- the best-matching references are linked
- no unrelated weak-match references are linked

### 9. PDF Metadata Preferred Over AI When Useful

Goal:
Verify that good embedded PDF metadata wins unless explicitly overridden.

Setup:

- use `fixtures/pdf/metadata_only_report.pdf` with clean title/author metadata
- provide a Gemini response that is different but lower-priority

Execution:

- run analysis

Assertions:

- final metadata uses the PDF metadata path by default
- AI metadata is still stored separately
- the report shows the final metadata and preserves PDF/AI source columns

### 10. Gemini Upload Reuse

Goal:
Verify that a previously uploaded Gemini file is reused when still valid.

Setup:

- seed a document row with `gemini_file_name` and `gemini_file_uri`
- use a thin fake Gemini client at the API boundary
- configure one test where `client.files.get()` succeeds
- configure one test where it fails and forces re-upload

Execution:

- run document analysis

Assertions:

- valid cached uploads are reused without upload
- invalid cached uploads cause a new upload
- updated URI/name values are written back to SQLite

## Slow Or Optional Tests

These are useful before releases, but should not be required for every quick
local run.

### 11. Browser Fallback Ordering

Goal:
Verify the fetch order:
`httpx -> httpx -> browser -> manual queue`

Setup:

- simulate an HTTP source that:
  - fails twice under `httpx`
  - still does not yield a PDF through browser fetch

Execution:

- run the download workflow for one reference

Assertions:

- URL fetch log records two `httpx` attempts first
- browser attempt is recorded after the HTTP attempts
- failure lands in manual fetch output

Note:

- this can still be mostly deterministic if the HTTP and browser layers are
  exercised against a local test server rather than the public internet

### 12. Search Result To Landing Page PDF Discovery

Goal:
Verify the search flow:

1. Google Custom Search first-page PDF results
2. if none download, fetch first landing page
3. inspect landing page links for PDFs
4. stop there if still none

Setup:

- use a fake Google search response
- use local HTML fixtures for the landing page
- use a local PDF fixture linked from the page

Execution:

- run one search-backed reference through the workflow

Assertions:

- the pipeline downloads all top-level PDFs returned by search
- when top-level results are not PDFs, it inspects the first landing page
- it does not wander indefinitely past the intended stopping point

## Fixtures Needed

### Chat Fixtures

- `minimal_chat.json`
  One or two clean references.

- `duplicate_references_chat.json`
  Same reference repeated multiple times, plus one near-duplicate.

- `unresolved_chat.json`
  References that require search/manual handling.

### PDF Fixtures

- `relevant_quantum_report.pdf`
  Contains concrete CRQC actions such as decryption, signature forgery, or key
  recovery.

- `irrelevant_policy_report.pdf`
  Mentions quantum computing generally but does not answer the CRQC question.

- `metadata_only_report.pdf`
  Clean embedded title/author/year metadata.

The fixture PDFs should be small and born-digital so extraction stays fast and
stable.

## Minimal Mocking Policy

Allowed fakes:

- Gemini API client
- Google Custom Search HTTP response
- live remote HTTP endpoints
- Playwright browser calls when a local test server is impractical

Avoid mocking:

- SQLite operations
- Pydantic models
- report generation functions
- filesystem operations inside the temp workspace
- the main orchestration flow

For the dedicated `gemini_live` tests above, avoid mocking Gemini itself. Those
tests exist specifically to verify the live API contract with very small,
low-cost inputs.

## Suggested Execution Buckets

### `fast`

- ingest chat export
- duplicate suppression
- manual PDF ingest and analysis
- relevance filtered report
- manual fetch queue
- rerun idempotency
- missing file reconciliation

### `medium`

- human-named manual PDF matching
- PDF metadata preferred over AI
- Gemini upload reuse

### `slow`

- browser fallback ordering
- search result to landing page PDF discovery

### `gemini_live`

- metadata extraction call
- author normalization call
- relevance analysis call
- relevance negative case
- Gemini upload reuse
- combined PDF-tools live contract test

## First Tests To Implement

If we only write three tests first, they should be:

1. `test_rerun_idempotency`
2. `test_manual_pdf_ingest_generates_relevance_filtered_report`
3. `test_manual_fetch_queue_contains_unresolved_failures`

Those three cover the core promises of the project:

- rerunnable operation
- successful ingestion and analysis
- visible handling of failures

## Next Tests After That

Once the first three workflow tests exist, the next highest-value additions are:

1. `test_pdf_tools_metadata_extraction_live`
2. `test_pdf_tools_relevance_live`
3. `test_pdf_tools_upload_reuse_live`

Those give direct confidence that the live Gemini boundary still works while
keeping cost low.
