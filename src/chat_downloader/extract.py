import argparse
import json
import logging
from pathlib import Path

from .constants import DEFAULT_EXTRACTED_JSONL_PATH, DEFAULT_EXTRACT_LOG_FILE
from .models import ArticleRecord
from .utils import (
    build_search_query,
    build_search_url,
    build_search_terms,
    clean_url,
    compute_record_hash,
    configure_logging,
    contains_url_only,
    dedupe_key,
    derive_url_candidates,
    extract_explicit_urls,
    infer_authors,
    infer_first_author_last_name,
    infer_title,
    infer_year,
    looks_like_reference_block,
    normalize_dedupe_text,
    normalize_whitespace,
    prefer_record,
    split_paragraphs,
    write_jsonl,
)

LOGGER = logging.getLogger(__name__)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_json", type=Path, help="Path to the Gemini export JSON.")
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_EXTRACTED_JSONL_PATH,
        help="Path to the extracted JSONL file.",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=DEFAULT_EXTRACT_LOG_FILE,
        help="Optional log file path.",
    )
    parser.add_argument(
        "--strict-url",
        action="store_true",
        help="Only emit records that include a URL or a derived URL.",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging.")
    return parser.parse_args()


def find_reference_context(paragraphs: list[str], index: int) -> str:
    start = max(0, index - 1)
    end = min(len(paragraphs), index + 2)
    return "\n\n".join(paragraphs[start:end]).strip()


def select_bibliographic_block(paragraphs: list[str], index: int) -> str | None:
    current = paragraphs[index]
    if not contains_url_only(current):
        return current
    for prior_index in range(index - 1, -1, -1):
        candidate = paragraphs[prior_index]
        if looks_like_reference_block(candidate):
            return candidate
        if len(normalize_whitespace(candidate)) > 160:
            break
    return None


def create_record(
    bibliographic_block: str,
    source_url: str | None,
    source_url_kind: str | None,
    raw_context: str,
    source_message_index: int,
) -> ArticleRecord:
    title = infer_title(bibliographic_block)
    year = infer_year(bibliographic_block)
    authors = infer_authors(bibliographic_block)
    first_author_last_name = infer_first_author_last_name(authors)
    likely_search_terms = build_search_terms(title, raw_context)
    search_query = None
    if not source_url:
        search_query = build_search_query(title, bibliographic_block, year)
        source_url = build_search_url(search_query)
        source_url_kind = "search"
    key_parts = [
        source_url or "",
        title or "",
        str(year or ""),
        normalize_dedupe_text(bibliographic_block),
    ]
    record_hash = compute_record_hash(key_parts)
    return ArticleRecord(
        source_url=clean_url(source_url) if source_url else None,
        source_url_kind=source_url_kind,
        search_query=search_query,
        bibliographic_block=bibliographic_block.strip(),
        title=title,
        year=year,
        likely_search_terms=likely_search_terms,
        authors=authors,
        first_author_last_name=first_author_last_name,
        raw_context=raw_context.strip(),
        source_message_index=source_message_index,
        record_hash=record_hash,
    )


def extract_line_records(message_text: str, message_index: int) -> list[ArticleRecord]:
    lines = [line.strip() for line in message_text.splitlines()]
    records: list[ArticleRecord] = []
    for idx, line in enumerate(lines):
        if not line or line == "+1":
            continue
        if idx > 0 and lines[idx - 1].isdigit():
            candidate = line
        else:
            candidate = line
        if not looks_like_reference_block(candidate):
            continue
        explicit_urls = extract_explicit_urls(candidate)
        derived_urls = derive_url_candidates(candidate)
        urls = explicit_urls or derived_urls or [None]
        context_lines = "\n".join(lines[max(0, idx - 1) : min(len(lines), idx + 3)]).strip()
        for url in urls:
            records.append(
                create_record(
                    bibliographic_block=candidate,
                    source_url=url,
                    source_url_kind="explicit" if explicit_urls else ("derived" if derived_urls else None),
                    raw_context=context_lines,
                    source_message_index=message_index,
                )
            )
    return records


def extract_message_records(message_text: str, message_index: int, strict_url: bool) -> list[ArticleRecord]:
    paragraphs = split_paragraphs(message_text)
    records: list[ArticleRecord] = []
    for idx, paragraph in enumerate(paragraphs):
        urls = extract_explicit_urls(paragraph)
        derived_urls = [] if urls else derive_url_candidates(paragraph)
        has_reference_shape = looks_like_reference_block(paragraph)

        if contains_url_only(paragraph):
            bibliographic_block = select_bibliographic_block(paragraphs, idx)
            if not bibliographic_block:
                continue
            raw_context = find_reference_context(paragraphs, idx)
            for url in urls:
                records.append(
                    create_record(
                        bibliographic_block=bibliographic_block,
                        source_url=url,
                        source_url_kind="explicit",
                        raw_context=raw_context,
                        source_message_index=message_index,
                    )
                )
            continue

        if has_reference_shape or urls or derived_urls:
            candidate_urls = urls or derived_urls or [None]
            if strict_url and candidate_urls == [None]:
                continue
            raw_context = find_reference_context(paragraphs, idx)
            for url in candidate_urls:
                records.append(
                    create_record(
                        bibliographic_block=paragraph,
                        source_url=url,
                        source_url_kind="explicit" if urls else ("derived" if derived_urls else None),
                        raw_context=raw_context,
                        source_message_index=message_index,
                    )
                )
    records.extend(extract_line_records(message_text, message_index))
    return records


def deduplicate_records(records: list[ArticleRecord]) -> list[ArticleRecord]:
    deduped: dict[str, ArticleRecord] = {}
    for record in records:
        key = dedupe_key(record)
        if key in deduped:
            deduped[key] = prefer_record(record, deduped[key])
        else:
            deduped[key] = record
    return list(deduped.values())


def extract_records_from_payload(payload: dict, *, strict_url: bool = False) -> list[ArticleRecord]:
    messages = payload.get("messages", [])
    extracted: list[ArticleRecord] = []
    for message_index, message in enumerate(messages):
        if message.get("role") != "Response":
            continue
        say = message.get("say", "")
        message_records = extract_message_records(say, message_index, strict_url=strict_url)
        LOGGER.debug("Message %s yielded %s candidate records", message_index, len(message_records))
        extracted.extend(message_records)
    deduped = deduplicate_records(extracted)
    deduped.sort(key=lambda record: (record.year or 9999, record.title or "", record.source_url or ""))
    return deduped


def extract_records_from_path(path: Path, *, strict_url: bool = False) -> list[ArticleRecord]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return extract_records_from_payload(payload, strict_url=strict_url)


def main() -> int:
    args = parse_args()
    configure_logging(args.log_file, verbose=args.verbose)
    LOGGER.info("Loading Gemini export from %s", args.input_json)
    payload = json.loads(args.input_json.read_text(encoding="utf-8"))
    extracted: list[ArticleRecord] = []
    for message_index, message in enumerate(payload.get("messages", [])):
        if message.get("role") != "Response":
            continue
        say = message.get("say", "")
        message_records = extract_message_records(say, message_index, strict_url=args.strict_url)
        LOGGER.debug("Message %s yielded %s candidate records", message_index, len(message_records))
        extracted.extend(message_records)

    deduped = deduplicate_records(extracted)
    deduped.sort(key=lambda record: (record.year or 9999, record.title or "", record.source_url or ""))
    write_jsonl(args.output, deduped)
    LOGGER.info(
        "Extraction complete: %s raw candidates, %s deduplicated records written to %s",
        len(extracted),
        len(deduped),
        args.output,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
