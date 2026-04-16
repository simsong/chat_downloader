# Design Rationale

This document explains the reasoning behind the system design.

## Purpose

The project is not merely a downloader. It is a document acquisition and reconciliation pipeline designed to turn a noisy exported search record into a durable, auditable, and progressively improving corpus.

## Primary Design Problem

The source material is unreliable in several ways:

- the export may contain incomplete or incorrect references
- search engines may return unrelated but plausible-looking PDFs
- publishers may block automated access
- PDFs may contain poor or junk metadata
- the same PDF may be discovered through many different citation paths

No single layer can be treated as authoritative.

## Fundamental Object

The central design choice is to treat the PDF itself, identified by `sha256`, as the fundamental object.

Everything else is contextual:

- reference records are hypotheses
- search results are acquisition paths
- filenames are presentation
- reports are views

The PDF content is the durable unit.

## Why Content-Addressed Storage

Human-readable filenames are unstable because metadata improves over time.

If files are named immediately using guessed metadata:

- duplicates proliferate
- renames become fragile
- reruns become difficult to reason about
- incorrect titles can become embedded in the file layout

Storing files as `SHA256.pdf` makes the acquisition layer deterministic while allowing the reporting layer to evolve independently.

## Why SQLite Is The Source Of Truth

JSON sidecars are useful for debugging, but they are a poor canonical system of record because:

- they are hard to query globally
- relationship modeling is awkward
- aggregate reporting is cumbersome
- schema evolution is messy

SQLite is a better fit because the project requires:

- many-to-many relationships
- deduplication by content hash
- token and cost accounting
- repeatable state transitions
- a single source for reporting

The database is not just a convenience. It is what makes iterative reruns coherent.

## Why PDF Processing Happens Immediately

PDF analysis is intentionally coupled to download time.

Benefits:

- newly acquired files can be deduplicated immediately
- metadata improves before later phases depend on it
- model-assisted analysis can be parallelized with acquisition
- the database remains closer to complete after each run

Deferring PDF analysis to a later batch pass would simplify some control flow, but it would weaken the iterative workflow.

## Why Multiple Metadata Layers Are Preserved

There are three distinct metadata sources in the system:

1. citation-derived metadata from the source export
2. PDF-derived metadata from the file itself
3. model-derived metadata inferred from document content

These sources are not interchangeable.

They answer different questions:

- citation-derived metadata describes what the source export claimed
- PDF metadata describes what the file self-declares
- model-derived metadata describes what the document most likely is

Final metadata is therefore a decision, not a raw fact, and that decision should be stored explicitly.

## Why Model-Assisted Analysis Is Needed

Born-digital PDFs are easier than scanned archives, but they remain messy.

Common problems include:

- missing author or title metadata
- generic metadata
- institutional reports with no obvious human author
- mismatch between the discovered query and the actual file
- acronym and organization-name ambiguity

A purely local rule-based pipeline cannot resolve these cases reliably enough. Model-assisted analysis serves as a disambiguation layer rather than a replacement for deterministic logic.

## Why Author Normalization Is A Separate Step

Author naming is not just cosmetic.

It affects:

- report readability
- filename clarity
- grouping in spreadsheets
- handling of institutional sources

An author field can represent:

- a person
- an organization
- a program
- a journal

The filename token should therefore be selected deliberately.

The normalization rule is:

- use a common acronym when the source is an organization and the acronym is well established
- otherwise use the organization name
- otherwise use the first author last name

This is a semantic decision, not just string cleanup.

## Why Manual Intervention Is Built In

The system is expected to encounter:

- Cloudflare challenges
- CAPTCHAs
- access-control pages
- publisher-specific blocking

Treating these as terminal errors would make the workflow brittle.

Instead, the system supports a human-in-the-loop process:

- automation handles what it can
- blocked items are surfaced in a manual HTML queue
- files obtained manually are ingested on the next run

This makes the pipeline robust under real-world access constraints.

## Why Reporting Is A Separate Phase

Acquisition and presentation have different requirements.

Acquisition emphasizes:

- stable identity
- deduplication
- provenance

Presentation emphasizes:

- readable names
- grouped outputs
- confidence information
- cost summaries

Separating report generation from acquisition allows presentation rules to evolve without destabilizing storage.

## Trust Order

The trust order is:

1. file identity by `sha256`
2. verifiable PDF content
3. structured PDF metadata when it is specific and credible
4. model inference over content and metadata
5. original citation text from the source export
6. search engine ranking

This intentionally avoids trusting search results and filenames too early.

## Failure Philosophy

The system should prefer explicit, classifiable failure over silent incorrect success.

Examples:

- report `google_search_no_pdf` rather than downloading an unrelated PDF
- preserve multiple candidates rather than overwrite them prematurely
- record blocked sources in the manual fetch queue rather than hide them

The objective is not perfect accuracy in one pass. The objective is a pipeline that becomes more correct with each run.

## Architectural Separation

The architecture is organized around four conceptual layers:

1. ingestion
   reads source exports and manual PDFs

2. acquisition
   searches, downloads, deduplicates, and stores content-addressed files

3. interpretation
   extracts metadata, performs model-assisted analysis, and selects final normalized metadata

4. presentation
   generates reports, clones, spreadsheets, and manual action queues

This separation keeps the system understandable as it grows in complexity.
