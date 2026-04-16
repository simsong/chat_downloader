"""PDF processing and Gemini integration helpers.

Design notes for Gemini calls:

- We use Pydantic models for *both* output schemas and internal input context.
  This keeps the Python-side contract typed and testable.
- Gemini's `generate_content` interface gives us strong support for structured
  output schemas, but not a native "upload this Pydantic object" input channel.
  In practice the model consumes text parts and file parts.
- Because of that API shape, the typed input models in this module are still
  serialized into JSON text blocks before being sent to Gemini. This keeps the
  internal code clean without pretending the remote API accepts Python objects.
- Only the relevance analysis uploads the full PDF file. The metadata and
  author-normalization calls stay cheaper by sending typed JSON context instead.
"""

import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

from .constants import (
    DEFAULT_GEMINI_MODEL,
    GEMINI_FILE_UPLOAD_MAX_RETRIES,
    GEMINI_FILE_UPLOAD_RETRY_BACKOFF_SECONDS,
    GEMINI_MODEL_MAX_RETRIES,
    GEMINI_RETRY_BACKOFF_BASE_SECONDS,
    PDF_METADATA_MAX_PAGES,
)
from .models import (
    AuthorNormalizationResult,
    DocumentAIResult,
    DocumentFinalMetadata,
    DocumentRelevanceResult,
    PDFMetadata,
    RelevantThing,
)
from .pricing import estimate_usage_cost, get_model_pricing
from .utils import current_thread_label, infer_year, sanitize_filename_component

LOGGER = logging.getLogger(__name__)
_GENAI_IMPORT_ERROR: Exception | None = None
_MODEL_UNAVAILABLE_LOGGED = False

try:
    from google import genai
    from google.genai import errors
    from google.genai import types
except Exception as exc:  # noqa: BLE001
    genai = None
    errors = None
    types = None
    _GENAI_IMPORT_ERROR = exc

try:
    from pypdf import PdfReader
except Exception as exc:  # noqa: BLE001
    PdfReader = None
    if _GENAI_IMPORT_ERROR is None:
        _GENAI_IMPORT_ERROR = exc


GENERIC_TITLES = {
    "",
    "untitled",
    "document",
    "report",
    "article",
    "microsoft word",
}

GENERIC_AUTHORS = {
    "",
    "administrator",
    "admin",
    "user",
    "unknown",
    "microsoft office user",
}


class _MetadataExtractionResponse(BaseModel):
    title: str | None = None
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    document_type: str | None = None
    organization_name: str | None = None
    organization_acronym: str | None = None
    author_token: str | None = None
    confidence: float = 0.0
    reasoning_notes: str | None = None


class _AuthorNormalizationResponse(BaseModel):
    author_display: str | None = None
    author_filename_token: str | None = None
    organization_name: str | None = None
    organization_acronym: str | None = None
    reasoning_notes: str | None = None


class _RelevantThingResponse(BaseModel):
    summary: str
    page_number: int | None = None


class _DocumentRelevanceResponse(BaseModel):
    relevance_score: int = 1
    responsive: bool = False
    relevant_things: list[_RelevantThingResponse] = Field(default_factory=list)
    reasoning_notes: str | None = None


class _SearchContextReference(BaseModel):
    record_hash: str | None = None
    title: str | None = None
    search_query: str | None = None
    source_url: str | None = None
    bibliographic_block: str | None = None


class _SearchContext(BaseModel):
    references: list[_SearchContextReference] = Field(default_factory=list)
    storage_path: str | None = None
    sha256: str | None = None


class _MetadataAnalysisInput(BaseModel):
    search_context: _SearchContext
    pdf_metadata: PDFMetadata


class _AuthorNormalizationInput(BaseModel):
    author_candidates: list[str] = Field(default_factory=list)
    organization_name: str | None = None
    organization_acronym: str | None = None
    search_context: _SearchContext


class _RelevanceAnalysisInput(BaseModel):
    research_question: str
    search_context: _SearchContext
    pdf_metadata: PDFMetadata


def require_pdf_support() -> None:
    if PdfReader is None:
        raise RuntimeError("pypdf is required for PDF processing")


def file_hashes(path: Path) -> tuple[str, str, int]:
    sha256 = hashlib.sha256()
    md5 = hashlib.md5()  # noqa: S324 - required for legacy interoperability
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            size += len(chunk)
            sha256.update(chunk)
            md5.update(chunk)
    return sha256.hexdigest(), md5.hexdigest(), size


def bytes_hashes(payload: bytes) -> tuple[str, str, int]:
    sha256 = hashlib.sha256(payload).hexdigest()
    md5 = hashlib.md5(payload).hexdigest()  # noqa: S324 - required for legacy interoperability
    return sha256, md5, len(payload)


def _clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = re.sub(r"\s+", " ", value).strip()
    return cleaned or None


def _split_author_text(value: str | None) -> list[str]:
    cleaned = _clean_text(value)
    if not cleaned:
        return []
    normalized = cleaned.replace(";", ",").replace(" and ", ",")
    authors = []
    for part in normalized.split(","):
        item = _clean_text(part)
        if not item:
            continue
        if item.lower() in GENERIC_AUTHORS:
            continue
        authors.append(item)
    return authors


def _looks_generic_title(value: str | None) -> bool:
    cleaned = (_clean_text(value) or "").lower()
    if cleaned in GENERIC_TITLES:
        return True
    if cleaned.startswith("microsoft word"):
        return True
    return False


def _infer_document_type(text: str, title: str | None) -> str | None:
    haystack = f"{title or ''}\n{text}".lower()
    if any(token in haystack for token in ("technical report", "white paper", "whitepaper", "policy brief")):
        return "report"
    if "thesis" in haystack or "dissertation" in haystack:
        return "thesis"
    if "proceedings" in haystack or "conference" in haystack:
        return "conference paper"
    if any(token in haystack for token in ("journal", "vol.", "issue", "doi")):
        return "journal article"
    return None


def _metadata_quality(title: str | None, authors: list[str], raw: dict[str, str]) -> str:
    if not raw:
        return "missing"
    useful_title = bool(title and not _looks_generic_title(title))
    useful_authors = bool(authors)
    if useful_title and useful_authors:
        return "useful"
    if useful_title or useful_authors:
        return "partial"
    return "junk"


def _year_from_pdf_date(value: str | None) -> int | None:
    cleaned = _clean_text(value)
    if not cleaned:
        return None
    if cleaned.startswith("D:"):
        cleaned = cleaned[2:]
    match = re.match(r"(\d{4})(\d{2})?(\d{2})?", cleaned)
    if match:
        year = int(match.group(1))
        if 1900 <= year <= 2100:
            return year
    try:
        parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError:
        return None
    if 1900 <= parsed.year <= 2100:
        return parsed.year
    return None


def extract_pdf_metadata(path: Path, max_pages: int = PDF_METADATA_MAX_PAGES) -> PDFMetadata:
    require_pdf_support()
    reader = PdfReader(str(path))
    raw_metadata = reader.metadata or {}
    raw: dict[str, str] = {}
    for key, value in raw_metadata.items():
        cleaned = _clean_text(str(value)) if value is not None else None
        if cleaned:
            raw[str(key)] = cleaned

    title = _clean_text(raw.get("/Title") or raw.get("Title"))
    if _looks_generic_title(title):
        title = None
    authors = _split_author_text(raw.get("/Author") or raw.get("Author"))
    creation_date = _clean_text(raw.get("/CreationDate") or raw.get("CreationDate"))
    modification_date = _clean_text(raw.get("/ModDate") or raw.get("ModDate"))
    year = _year_from_pdf_date(creation_date) or _year_from_pdf_date(modification_date) or infer_year("\n".join(raw.values()))

    extracted_pages: list[str] = []
    page_count = len(reader.pages)
    for index in range(min(page_count, max_pages)):
        try:
            text = reader.pages[index].extract_text() or ""
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Unable to extract text from %s page %s: %s", path, index + 1, exc)
            text = ""
        text = _clean_text(text) or ""
        if text:
            extracted_pages.append(text)

    extracted_text = "\n\n".join(extracted_pages)
    if title is None and extracted_text:
        first_line = extracted_text.splitlines()[0].strip()
        if 8 <= len(first_line) <= 240 and not first_line.lower().startswith("abstract"):
            title = first_line
    if year is None and extracted_text:
        year = infer_year(extracted_text[:2000])

    return PDFMetadata(
        title_pdf=title,
        authors_pdf=authors,
        year_pdf=year,
        creation_date_pdf=creation_date,
        modification_date_pdf=modification_date,
        document_type_pdf=_infer_document_type(extracted_text, title),
        subject_pdf=_clean_text(raw.get("/Subject") or raw.get("Subject")),
        creator_pdf=_clean_text(raw.get("/Creator") or raw.get("Creator")),
        producer_pdf=_clean_text(raw.get("/Producer") or raw.get("Producer")),
        metadata_raw=raw,
        metadata_quality=_metadata_quality(title, authors, raw),
        extracted_first_pages_text=extracted_text,
    )


def page_count(path: Path) -> int | None:
    if PdfReader is None:
        return None
    try:
        return len(PdfReader(str(path)).pages)
    except Exception:  # noqa: BLE001
        return None


def get_pricing_snapshot(model_name: str) -> dict[str, Any]:
    pricing = get_model_pricing(model_name)
    return {
        "model_name": pricing.model_name,
        "input_usd_per_million_tokens": pricing.input_usd_per_million_tokens,
        "output_usd_per_million_tokens": pricing.output_usd_per_million_tokens,
    }


def _build_client() -> Any:
    if genai is None:
        raise RuntimeError(f"google-genai is not available: {_GENAI_IMPORT_ERROR}")
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set")
    return genai.Client(api_key=api_key)


def _log_model_unavailable_once(message: str) -> None:
    global _MODEL_UNAVAILABLE_LOGGED
    if _MODEL_UNAVAILABLE_LOGGED:
        return
    LOGGER.info(message)
    _MODEL_UNAVAILABLE_LOGGED = True


def _is_retryable_exception(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(token in message for token in ("429", "rate limit", "resource exhausted", "temporarily unavailable"))


def _is_retryable_file_exception(exc: Exception) -> bool:
    if isinstance(exc, (httpx.ReadError, httpx.ConnectError, httpx.TimeoutException, OSError)):
        return True
    message = str(exc).lower()
    return any(
        token in message
        for token in (
            "bad record mac",
            "ssl",
            "tls",
            "timed out",
            "timeout",
            "connection reset",
            "temporarily unavailable",
            "503",
            "502",
            "500",
        )
    )


def _as_search_context(payload: dict[str, Any]) -> _SearchContext:
    return _SearchContext.model_validate(payload)


def _json_payload(value: BaseModel | dict[str, Any] | list[Any]) -> dict[str, Any] | list[Any]:
    if isinstance(value, BaseModel):
        return value.model_dump()
    return value


def _json_block(label: str, value: BaseModel | dict[str, Any] | list[Any]) -> str:
    # Gemini does not accept a native "typed object" request channel here, so we
    # serialize validated Pydantic input models into explicit JSON text blocks.
    return f"{label} JSON:\n{json.dumps(_json_payload(value), indent=2, sort_keys=True)}"


def _usage_payload_from_response(response: Any, model: str) -> dict[str, Any]:
    usage = getattr(response, "usage_metadata", None)
    return {
        "prompt_tokens": getattr(usage, "prompt_token_count", 0) or 0,
        "candidate_tokens": getattr(usage, "candidates_token_count", 0) or 0,
        "total_tokens": getattr(usage, "total_token_count", 0) or 0,
        "model_version": getattr(response, "model_version", model) or model,
        "response_text": getattr(response, "text", "") or "",
    }


def _model_call_with_backoff(
    client: Any,
    *,
    model: str,
    prompt: str | None,
    schema: type[BaseModel],
    call_type: str,
    call_context: dict[str, Any],
    contents: list[Any] | None = None,
    prompt_json: dict[str, Any] | None = None,
) -> tuple[BaseModel, Any, dict[str, Any], list[dict[str, Any]]]:
    if types is None:
        raise RuntimeError("google-genai types module is not available")
    last_exc: Exception | None = None
    call_logs: list[dict[str, Any]] = []
    pricing_snapshot = get_pricing_snapshot(model)
    for attempt in range(1, GEMINI_MODEL_MAX_RETRIES + 1):
        thread_label = current_thread_label()
        started_at = time.perf_counter()
        try:
            request_contents = contents
            if request_contents is None:
                request_contents = [types.Part.from_text(text=prompt or "")]
            response = client.models.generate_content(
                model=model,
                contents=request_contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_json_schema=schema.model_json_schema(),
                ),
            )
            duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
            parsed = schema.model_validate_json(response.text)
            usage_payload = _usage_payload_from_response(response, model)
            cost = estimate_usage_cost(
                model,
                prompt_tokens=usage_payload["prompt_tokens"],
                candidate_tokens=usage_payload["candidate_tokens"],
            )
            LOGGER.info(
                "Gemini %s succeeded on thread=%s attempt=%s in %.1f ms",
                call_type,
                thread_label,
                attempt,
                duration_ms,
            )
            call_logs.append(
                {
                    "call_type": call_type,
                    "model_name": model,
                    "attempt_number": attempt,
                    "status": "success",
                    "error_text": None,
                    "prompt_json": prompt_json or {"prompt": prompt, "context": call_context},
                    "response_json": {
                        "response_text": response.text,
                        "model_version": usage_payload["model_version"],
                    },
                    "prompt_tokens": usage_payload["prompt_tokens"],
                    "candidate_tokens": usage_payload["candidate_tokens"],
                    "total_tokens": usage_payload["total_tokens"],
                    "input_cost_usd": cost.input_cost_usd,
                    "output_cost_usd": cost.output_cost_usd,
                    "total_cost_usd": cost.total_cost_usd,
                    "pricing_snapshot": pricing_snapshot,
                    "duration_ms": duration_ms,
                    "thread_label": thread_label,
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                }
            )
            return parsed, response, usage_payload, call_logs
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
            LOGGER.warning(
                "Gemini %s failed on thread=%s attempt=%s in %.1f ms: %s",
                call_type,
                thread_label,
                attempt,
                duration_ms,
                exc,
            )
            call_logs.append(
                {
                    "call_type": call_type,
                    "model_name": model,
                    "attempt_number": attempt,
                    "status": "failed",
                    "error_text": str(exc),
                    "prompt_json": prompt_json or {"prompt": prompt, "context": call_context},
                    "response_json": {},
                    "prompt_tokens": 0,
                    "candidate_tokens": 0,
                    "total_tokens": 0,
                    "input_cost_usd": 0.0,
                    "output_cost_usd": 0.0,
                    "total_cost_usd": 0.0,
                    "pricing_snapshot": pricing_snapshot,
                    "duration_ms": duration_ms,
                    "thread_label": thread_label,
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                }
            )
            if not _is_retryable_exception(exc) or attempt == GEMINI_MODEL_MAX_RETRIES:
                break
            sleep_seconds = GEMINI_RETRY_BACKOFF_BASE_SECONDS**attempt
            LOGGER.warning(
                "Model call failed on attempt %s/%s: %s; retrying in %ss",
                attempt,
                GEMINI_MODEL_MAX_RETRIES,
                exc,
                sleep_seconds,
            )
            time.sleep(sleep_seconds)
    raise RuntimeError(f"Model call failed: {last_exc}") from last_exc


def _wait_for_uploaded_file(client: Any, uploaded_file: Any) -> Any:
    state = getattr(uploaded_file, "state", None)
    while state is not None and getattr(state, "name", "") == "PROCESSING":
        LOGGER.info("Waiting for Gemini to finish processing %s", getattr(uploaded_file, "name", "<unknown>"))
        time.sleep(2)
        uploaded_file = client.files.get(name=uploaded_file.name)
        state = getattr(uploaded_file, "state", None)
    if state is not None and getattr(state, "name", "") == "FAILED":
        raise RuntimeError(f"Gemini failed to process uploaded file {getattr(uploaded_file, 'name', '<unknown>')}")
    return uploaded_file


def _reusable_uploaded_pdf(
    client: Any,
    *,
    pdf_path: Path,
    cached_file_name: str | None,
    cached_file_uri: str | None,
) -> tuple[Any | None, dict[str, str | None] | None, list[dict[str, Any]]]:
    thread_label = current_thread_label()
    call_logs: list[dict[str, Any]] = []
    if cached_file_name and errors is not None:
        started_at = time.perf_counter()
        try:
            remote_file = client.files.get(name=cached_file_name)
            remote_file = _wait_for_uploaded_file(client, remote_file)
            remote_uri = getattr(remote_file, "uri", None)
            if cached_file_uri and remote_uri and cached_file_uri != remote_uri:
                LOGGER.info(
                    "Gemini file URI changed for %s; refreshing cached URI.",
                    cached_file_name,
                )
            duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
            LOGGER.info(
                "Gemini relevance_file_reuse succeeded on thread=%s in %.1f ms for %s",
                thread_label,
                duration_ms,
                pdf_path,
            )
            call_logs.append(
                {
                    "call_type": "relevance_file_reuse",
                    "model_name": "files-api",
                    "attempt_number": 1,
                    "status": "success",
                    "error_text": None,
                    "prompt_json": {
                        "pdf_path": str(pdf_path),
                        "cached_file_name": cached_file_name,
                        "cached_file_uri": cached_file_uri,
                    },
                    "response_json": {
                        "gemini_file_name": getattr(remote_file, "name", None),
                        "gemini_file_uri": remote_uri or cached_file_uri,
                    },
                    "prompt_tokens": 0,
                    "candidate_tokens": 0,
                    "total_tokens": 0,
                    "input_cost_usd": 0.0,
                    "output_cost_usd": 0.0,
                    "total_cost_usd": 0.0,
                    "pricing_snapshot": {},
                    "duration_ms": duration_ms,
                    "thread_label": thread_label,
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                }
            )
            return remote_file, {
                "gemini_file_name": getattr(remote_file, "name", None),
                "gemini_file_uri": remote_uri or cached_file_uri,
            }, call_logs
        except errors.ClientError as exc:
            duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
            LOGGER.info("Cached Gemini upload %s is no longer available; re-uploading %s", cached_file_name, pdf_path)
            call_logs.append(
                {
                    "call_type": "relevance_file_reuse",
                    "model_name": "files-api",
                    "attempt_number": 1,
                    "status": "failed",
                    "error_text": str(exc),
                    "prompt_json": {
                        "pdf_path": str(pdf_path),
                        "cached_file_name": cached_file_name,
                        "cached_file_uri": cached_file_uri,
                    },
                    "response_json": {},
                    "prompt_tokens": 0,
                    "candidate_tokens": 0,
                    "total_tokens": 0,
                    "input_cost_usd": 0.0,
                    "output_cost_usd": 0.0,
                    "total_cost_usd": 0.0,
                    "pricing_snapshot": {},
                    "duration_ms": duration_ms,
                    "thread_label": thread_label,
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                }
            )

    LOGGER.info("Uploading %s to Gemini for relevance analysis on thread=%s", pdf_path, thread_label)
    last_exc: Exception | None = None
    for attempt in range(1, GEMINI_FILE_UPLOAD_MAX_RETRIES + 1):
        started_at = time.perf_counter()
        try:
            remote_file = client.files.upload(file=str(pdf_path))
            remote_file = _wait_for_uploaded_file(client, remote_file)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
            retryable = _is_retryable_file_exception(exc)
            LOGGER.warning(
                "Gemini relevance_file_upload failed on thread=%s attempt=%s/%s in %.1f ms for %s: %s",
                thread_label,
                attempt,
                GEMINI_FILE_UPLOAD_MAX_RETRIES,
                duration_ms,
                pdf_path,
                exc,
            )
            call_logs.append(
                {
                    "call_type": "relevance_file_upload",
                    "model_name": "files-api",
                    "attempt_number": attempt,
                    "status": "failed",
                    "error_text": str(exc),
                    "prompt_json": {
                        "pdf_path": str(pdf_path),
                        "cached_file_name": cached_file_name,
                        "cached_file_uri": cached_file_uri,
                    },
                    "response_json": {},
                    "prompt_tokens": 0,
                    "candidate_tokens": 0,
                    "total_tokens": 0,
                    "input_cost_usd": 0.0,
                    "output_cost_usd": 0.0,
                    "total_cost_usd": 0.0,
                    "pricing_snapshot": {},
                    "duration_ms": duration_ms,
                    "thread_label": thread_label,
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                }
            )
            if not retryable or attempt == GEMINI_FILE_UPLOAD_MAX_RETRIES:
                LOGGER.error(
                    "Gemini upload exhausted retries for %s on thread=%s; skipping relevance analysis.",
                    pdf_path,
                    thread_label,
                )
                return None, None, call_logs
            sleep_seconds = GEMINI_FILE_UPLOAD_RETRY_BACKOFF_SECONDS**attempt
            LOGGER.info(
                "Retrying Gemini file upload for %s in %ss",
                pdf_path,
                sleep_seconds,
            )
            time.sleep(sleep_seconds)
            continue
        duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
        LOGGER.info(
            "Gemini relevance_file_upload succeeded on thread=%s attempt=%s/%s in %.1f ms for %s",
            thread_label,
            attempt,
            GEMINI_FILE_UPLOAD_MAX_RETRIES,
            duration_ms,
            pdf_path,
        )
        call_logs.append(
            {
                "call_type": "relevance_file_upload",
                "model_name": "files-api",
                "attempt_number": attempt,
                "status": "success",
                "error_text": None,
                "prompt_json": {
                    "pdf_path": str(pdf_path),
                    "cached_file_name": cached_file_name,
                    "cached_file_uri": cached_file_uri,
                },
                "response_json": {
                    "gemini_file_name": getattr(remote_file, "name", None),
                    "gemini_file_uri": getattr(remote_file, "uri", None),
                },
                "prompt_tokens": 0,
                "candidate_tokens": 0,
                "total_tokens": 0,
                "input_cost_usd": 0.0,
                "output_cost_usd": 0.0,
                "total_cost_usd": 0.0,
                "pricing_snapshot": {},
                "duration_ms": duration_ms,
                "thread_label": thread_label,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            }
        )
        return remote_file, {
            "gemini_file_name": getattr(remote_file, "name", None),
            "gemini_file_uri": getattr(remote_file, "uri", None),
        }, call_logs
    LOGGER.error("Gemini upload failed unexpectedly for %s: %s", pdf_path, last_exc)
    return None, None, call_logs


def analyze_document_with_model(
    *,
    pdf_metadata: PDFMetadata,
    search_context: dict[str, Any],
    model: str = DEFAULT_GEMINI_MODEL,
) -> tuple[DocumentAIResult | None, dict[str, Any] | None, list[dict[str, Any]]]:
    try:
        client = _build_client()
    except Exception as exc:  # noqa: BLE001
        _log_model_unavailable_once(f"Model analysis unavailable: {exc}")
        return None, None, []

    request_context = _MetadataAnalysisInput(
        search_context=_as_search_context(search_context),
        pdf_metadata=pdf_metadata,
    )
    prompt = (
        "You are a careful bibliographic extractor.\n"
        "Given PDF metadata, extracted text from the first four pages of a born-digital PDF, "
        "and the search context that located the file, determine the most likely title, authors, "
        "publication year, and document type.\n"
        "Use organization_name and organization_acronym when the work is institution-authored.\n"
        "author_token should be the token best suited for filenames and report display.\n"
        "Return only information you can support from the evidence.\n\n"
        f"{_json_block('Metadata analysis input', request_context)}\n"
    )

    parsed, _response, usage, call_logs = _model_call_with_backoff(
        client,
        model=model,
        prompt=prompt,
        schema=_MetadataExtractionResponse,
        call_type="metadata_extraction",
        call_context=request_context.model_dump(),
        prompt_json={"prompt": prompt, "request_context": request_context.model_dump()},
    )
    ai_result = DocumentAIResult.model_validate(parsed.model_dump())
    return ai_result, usage, call_logs


def normalize_author_with_model(
    *,
    author_candidates: list[str],
    organization_name: str | None,
    organization_acronym: str | None,
    search_context: dict[str, Any],
    model: str = DEFAULT_GEMINI_MODEL,
) -> tuple[AuthorNormalizationResult | None, dict[str, Any] | None, list[dict[str, Any]]]:
    try:
        client = _build_client()
    except Exception as exc:  # noqa: BLE001
        _log_model_unavailable_once(f"Author normalization unavailable: {exc}")
        return None, None, []

    request_context = _AuthorNormalizationInput(
        author_candidates=author_candidates,
        organization_name=organization_name,
        organization_acronym=organization_acronym,
        search_context=_as_search_context(search_context),
    )
    prompt = (
        "You are normalizing authors for filenames and reports.\n"
        "Choose the best display author and filename token.\n"
        "If the source is an organization with a common acronym, use the acronym.\n"
        "Otherwise use the organization name. If it is not organization-authored, use the first author's last name.\n"
        "Return only structured data.\n\n"
        f"{_json_block('Author normalization input', request_context)}\n"
    )

    parsed, _response, usage, call_logs = _model_call_with_backoff(
        client,
        model=model,
        prompt=prompt,
        schema=_AuthorNormalizationResponse,
        call_type="author_normalization",
        call_context=request_context.model_dump(),
        prompt_json={"prompt": prompt, "request_context": request_context.model_dump()},
    )
    result = AuthorNormalizationResult.model_validate(parsed.model_dump())
    return result, usage, call_logs


def analyze_pdf_relevance_with_model(
    *,
    pdf_path: Path,
    pdf_metadata: PDFMetadata,
    search_context: dict[str, Any],
    cached_file_name: str | None,
    cached_file_uri: str | None,
    model: str = DEFAULT_GEMINI_MODEL,
) -> tuple[
    DocumentRelevanceResult | None,
    dict[str, Any] | None,
    list[dict[str, Any]],
    dict[str, str | None] | None,
]:
    try:
        client = _build_client()
    except Exception as exc:  # noqa: BLE001
        _log_model_unavailable_once(f"Relevance analysis unavailable: {exc}")
        return None, None, [], None

    request_context = _RelevanceAnalysisInput(
        research_question="what specific things could be done with a cryptographically relevant quantum computer?",
        search_context=_as_search_context(search_context),
        pdf_metadata=pdf_metadata,
    )
    prompt = (
        "You are reviewing a born-digital PDF for one specific research question.\n"
        f"Question: {request_context.research_question}\n\n"
        "Score the document from 1 to 10 for whether it contains any information that helps answer that question.\n"
        "Set responsive=true only when the document contains at least one concrete, usable point.\n"
        "For relevant_things, extract every distinct concrete thing the document says could be done, enabled, broken, attacked, decrypted, forged, accelerated, or otherwise made possible by a cryptographically relevant quantum computer.\n"
        "Each summary must be 5 to 20 words and grounded in the document.\n"
        "Include the most relevant page number for each item when you can infer it.\n"
        "If the document is off-topic, return responsive=false and an empty relevant_things list.\n\n"
        f"{_json_block('Relevance analysis input', request_context)}\n"
    )

    remote_file, upload_cache, upload_call_logs = _reusable_uploaded_pdf(
        client,
        pdf_path=pdf_path,
        cached_file_name=cached_file_name,
        cached_file_uri=cached_file_uri,
    )
    if remote_file is None or upload_cache is None:
        return None, None, upload_call_logs, None
    file_uri = upload_cache.get("gemini_file_uri")
    if not file_uri:
        upload_call_logs.append(
            {
                "call_type": "relevance_file_upload",
                "model_name": "files-api",
                "attempt_number": 0,
                "status": "failed",
                "error_text": f"Gemini upload for {pdf_path} did not return a URI",
                "prompt_json": {"pdf_path": str(pdf_path)},
                "response_json": {},
                "prompt_tokens": 0,
                "candidate_tokens": 0,
                "total_tokens": 0,
                "input_cost_usd": 0.0,
                "output_cost_usd": 0.0,
                "total_cost_usd": 0.0,
                "pricing_snapshot": {},
                "duration_ms": None,
                "thread_label": current_thread_label(),
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            }
        )
        return None, None, upload_call_logs, None

    prompt_payload = {
        "prompt": prompt,
        "request_context": request_context.model_dump(),
        "gemini_file_name": upload_cache.get("gemini_file_name"),
        "gemini_file_uri": file_uri,
    }
    contents = [
        types.Part.from_text(text=prompt),
        types.Part.from_uri(file_uri=file_uri, mime_type="application/pdf"),
    ]
    parsed, _response, usage, call_logs = _model_call_with_backoff(
        client,
        model=model,
        prompt=prompt,
        schema=_DocumentRelevanceResponse,
        call_type="relevance_analysis",
        call_context=request_context.model_dump(),
        contents=contents,
        prompt_json=prompt_payload,
    )
    result = DocumentRelevanceResult(
        relevance_score=max(1, min(10, parsed.relevance_score)),
        responsive=parsed.responsive,
        relevant_things=[
            RelevantThing(summary=item.summary, page_number=item.page_number)
            for item in parsed.relevant_things
            if _clean_text(item.summary)
        ],
        reasoning_notes=parsed.reasoning_notes,
    )
    return result, usage, upload_call_logs + call_logs, {
        "gemini_file_name": getattr(remote_file, "name", None) or upload_cache.get("gemini_file_name"),
        "gemini_file_uri": getattr(remote_file, "uri", None) or file_uri,
    }


def _fallback_author_token(authors: list[str], organization_name: str | None, organization_acronym: str | None) -> AuthorNormalizationResult:
    if organization_acronym:
        token = sanitize_filename_component(organization_acronym)
        return AuthorNormalizationResult(
            author_display=organization_acronym,
            author_filename_token=token or organization_acronym,
            organization_name=organization_name,
            organization_acronym=organization_acronym,
            reasoning_notes="Used organization acronym.",
        )
    if organization_name:
        token = sanitize_filename_component(organization_name)
        return AuthorNormalizationResult(
            author_display=organization_name,
            author_filename_token=token or organization_name,
            organization_name=organization_name,
            organization_acronym=None,
            reasoning_notes="Used organization name.",
        )
    if authors:
        first = authors[0]
        last_name = first.replace(",", " ").split()[-1]
        token = sanitize_filename_component(last_name)
        return AuthorNormalizationResult(
            author_display=first,
            author_filename_token=token or last_name,
            reasoning_notes="Used first author last name.",
        )
    return AuthorNormalizationResult(
        author_display=None,
        author_filename_token=None,
        reasoning_notes="No author information available.",
    )


def choose_final_metadata(
    *,
    pdf_metadata: PDFMetadata,
    ai_result: DocumentAIResult | None,
    author_result: AuthorNormalizationResult | None,
    always_use_ai: bool,
) -> DocumentFinalMetadata:
    use_pdf_first = pdf_metadata.metadata_quality == "useful" and not always_use_ai
    title = pdf_metadata.title_pdf if use_pdf_first else None
    authors = list(pdf_metadata.authors_pdf) if use_pdf_first else []
    year = pdf_metadata.year_pdf if use_pdf_first else None
    document_type = pdf_metadata.document_type_pdf if use_pdf_first else None
    selection_reason = "Selected PDF metadata as primary source." if use_pdf_first else "Selected model-assisted metadata as primary source."

    if ai_result:
        title = title or ai_result.title
        authors = authors or list(ai_result.authors)
        if year is None:
            year = ai_result.year
        document_type = document_type or ai_result.document_type
    title = title or pdf_metadata.title_pdf
    authors = authors or list(pdf_metadata.authors_pdf)
    year = pdf_metadata.year_pdf or year
    document_type = document_type or pdf_metadata.document_type_pdf

    normalized_author = author_result or _fallback_author_token(
        authors,
        ai_result.organization_name if ai_result else None,
        ai_result.organization_acronym if ai_result else None,
    )

    return DocumentFinalMetadata(
        title=title,
        authors=authors,
        year=year,
        document_type=document_type,
        author_display=normalized_author.author_display,
        author_filename_token=normalized_author.author_filename_token,
        organization_name=normalized_author.organization_name or (ai_result.organization_name if ai_result else None),
        organization_acronym=normalized_author.organization_acronym or (ai_result.organization_acronym if ai_result else None),
        selection_reason=selection_reason,
        confidence=ai_result.confidence if ai_result else None,
        reasoning_notes=normalized_author.reasoning_notes or (ai_result.reasoning_notes if ai_result else None),
    )


def usage_to_cost_payload(model_name: str, usage_payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if usage_payload is None:
        return None
    pricing_snapshot = get_pricing_snapshot(model_name)
    cost = estimate_usage_cost(
        model_name,
        prompt_tokens=usage_payload.get("prompt_tokens", 0),
        candidate_tokens=usage_payload.get("candidate_tokens", 0),
    )
    return {
        "model_name": pricing_snapshot["model_name"],
        "prompt_tokens": usage_payload.get("prompt_tokens", 0),
        "candidate_tokens": usage_payload.get("candidate_tokens", 0),
        "total_tokens": usage_payload.get("total_tokens", 0),
        "input_cost_usd": cost.input_cost_usd,
        "output_cost_usd": cost.output_cost_usd,
        "total_cost_usd": cost.total_cost_usd,
        "pricing_snapshot": pricing_snapshot,
    }
