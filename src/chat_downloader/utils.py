import hashlib
import json
import logging
import re
import tempfile
import threading
import unicodedata
from pathlib import Path
from typing import Iterable, Sequence
from urllib.parse import quote_plus, urlparse

from .constants import MAX_INFERRED_YEAR, MIN_INFERRED_YEAR
from .models import ArticleRecord

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

URL_RE = re.compile(r"https?://[^\s<>\"]+")
DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+\b", re.IGNORECASE)
ARXIV_ID_RE = re.compile(r"\barXiv[:\s]*(\d{4}\.\d{4,5})(?:v\d+)?\b", re.IGNORECASE)
YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")

STOPWORDS = {
    "and",
    "about",
    "against",
    "algorithm",
    "algorithms",
    "article",
    "articles",
    "because",
    "being",
    "breakdown",
    "breakthrough",
    "classified",
    "computing",
    "computer",
    "could",
    "details",
    "discusses",
    "examines",
    "focus",
    "focuses",
    "for",
    "follows",
    "from",
    "foundational",
    "full",
    "hardware",
    "highlight",
    "highlights",
    "identity",
    "journal",
    "looking",
    "message",
    "more",
    "national",
    "offense",
    "offensive",
    "online",
    "paper",
    "physics",
    "policy",
    "post",
    "postquantum",
    "published",
    "quantum",
    "recent",
    "reference",
    "references",
    "report",
    "research",
    "risks",
    "safer",
    "security",
    "specific",
    "strategic",
    "studies",
    "systems",
    "target",
    "targeted",
    "technology",
    "threat",
    "threats",
    "title",
    "the",
    "their",
    "using",
    "what",
    "within",
    "would",
    "year",
}

TITLE_STOPWORDS = {
    "a",
    "an",
    "and",
    "for",
    "in",
    "of",
    "on",
    "the",
    "to",
    "with",
}

_THREAD_LABELS: dict[int, int] = {}
_THREAD_LABELS_LOCK = threading.Lock()
_NEXT_THREAD_LABEL = 0


def configure_logging(log_path: Path | None, verbose: bool = False) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format=LOG_FORMAT,
        handlers=handlers,
        force=True,
    )
    logging.getLogger("pypdf._reader").setLevel(logging.ERROR)
    logging.getLogger("google_genai.models").setLevel(logging.WARNING)


def current_thread_label() -> str:
    global _NEXT_THREAD_LABEL
    thread_ident = threading.get_ident()
    with _THREAD_LABELS_LOCK:
        label = _THREAD_LABELS.get(thread_ident)
        if label is None:
            label = _NEXT_THREAD_LABEL
            _THREAD_LABELS[thread_ident] = label
            _NEXT_THREAD_LABEL += 1
    return str(label)


def normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def split_paragraphs(text: str) -> list[str]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return [chunk.strip() for chunk in re.split(r"\n{2,}", normalized) if chunk.strip()]


def clean_url(url: str) -> str:
    cleaned = url.strip().rstrip(").,;]>")
    if cleaned.endswith("/full"):
        return cleaned
    return cleaned


def extract_explicit_urls(text: str) -> list[str]:
    seen: set[str] = set()
    urls: list[str] = []
    for match in URL_RE.finditer(text):
        cleaned = clean_url(match.group(0))
        if cleaned not in seen:
            seen.add(cleaned)
            urls.append(cleaned)
    return urls


def derive_url_candidates(text: str) -> list[str]:
    seen: set[str] = set()
    derived: list[str] = []
    for match in DOI_RE.finditer(text):
        candidate = f"https://doi.org/{match.group(0)}"
        if candidate not in seen:
            seen.add(candidate)
            derived.append(candidate)
    for match in ARXIV_ID_RE.finditer(text):
        candidate = f"https://arxiv.org/abs/{match.group(1)}"
        if candidate not in seen:
            seen.add(candidate)
            derived.append(candidate)
    return derived


def contains_url_only(text: str) -> bool:
    urls = extract_explicit_urls(text)
    if not urls:
        return False
    stripped = text
    for url in urls:
        stripped = stripped.replace(url, " ")
    return normalize_whitespace(stripped).strip("+-") == ""


def looks_like_reference_block(text: str) -> bool:
    compact = normalize_whitespace(text)
    if len(compact) < 20 or len(compact) > 450:
        return False
    if compact.endswith("?"):
        return False
    lowered = compact.lower()
    if any(
        lowered.startswith(prefix)
        for prefix in (
            "would you like",
            "the result",
            "the tool",
            "the key",
            "the vulnerability",
            "how access",
            "how specific",
            "target identification",
            "identified algorithms",
            "specific algorithms",
            "targets:",
            "mechanism:",
        )
    ):
        return False
    year_match = re.search(r"\(\d{4}\)|\b\d{4}\):|\b\d{4}\)\.", compact)
    if not year_match:
        return False
    if year_match.start() > 90:
        return False
    if compact.count(". ") > 5 and not derive_url_candidates(compact):
        return False
    return any(token in compact for token in (":", ").", "et al.", "arXiv"))


def normalize_dedupe_text(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-zA-Z0-9]+", " ", text)
    return normalize_whitespace(text).lower()


def normalized_url_key(url: str | None) -> str:
    if not url:
        return ""
    parsed = urlparse(url)
    normalized = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path}"
    return normalized.rstrip("/")


def compute_record_hash(parts: Sequence[str]) -> str:
    payload = "||".join(parts)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def infer_year(text: str) -> int | None:
    years = [int(match.group(0)) for match in YEAR_RE.finditer(text)]
    for year in years:
        if MIN_INFERRED_YEAR <= year <= MAX_INFERRED_YEAR:
            return year
    return None


def infer_authors(text: str) -> list[str]:
    compact = normalize_whitespace(text)
    year_match = re.search(r"\(\d{4}\)|\b\d{4}\):|\b\d{4}\)\.", compact)
    if not year_match:
        return []
    prefix = compact[: year_match.start()].strip(" .,:;-")
    if not prefix:
        return []

    apa_matches = re.findall(r"([A-Z][A-Za-z'`.-]+(?:\s+[A-Z][A-Za-z'`.-]+)*)\s*,\s*[A-Z]", prefix)
    if apa_matches:
        return [normalize_whitespace(match) for match in apa_matches]

    cleaned = prefix.replace(" et al.", "")
    parts = re.split(r"\s*(?:&| and |;)\s*", cleaned)
    authors = [normalize_whitespace(part.strip(" ,")) for part in parts if normalize_whitespace(part)]
    return authors[:5]


def infer_first_author_last_name(authors: Sequence[str]) -> str | None:
    if not authors:
        return None
    normalized = normalize_whitespace(authors[0]).replace(",", " ")
    normalized = re.sub(r"\bet al\.?\b", "", normalized, flags=re.IGNORECASE).strip()
    tokens = normalized.split()
    if not tokens:
        return None
    candidate = tokens[-1] if len(tokens) > 1 else tokens[0]
    return sanitize_filename_component(candidate) or None


def infer_title(text: str) -> str | None:
    compact = normalize_whitespace(text)
    compact = URL_RE.sub("", compact).strip()
    compact = re.sub(r"\(arXiv:\d{4}\.\d{4,5}(?:v\d+)?\)", "", compact, flags=re.IGNORECASE).strip()

    match = re.search(r"\(\d{4}\)[\.:]?\s*(.+)$", compact)
    if not match:
        match = re.search(r"\b\d{4}\):\s*(.+)$", compact)
    rest = match.group(1) if match else compact
    rest = rest.strip(" .:-")
    if not rest:
        return None

    segments = [segment.strip(" .") for segment in re.split(r"\.\s+", rest) if segment.strip(" .")]
    if not segments:
        return None
    first = segments[0]
    if len(first.split()) < 2 and len(segments) > 1:
        first = segments[1]
    return first[:240] if first else None


def build_search_terms(title: str | None, context: str) -> list[str]:
    tokens: list[str] = []
    title_tokens = re.findall(r"[A-Za-z][A-Za-z0-9-]{2,}", title or "")
    context_tokens = re.findall(r"[A-Za-z][A-Za-z0-9-]{2,}", context)
    for token in [*title_tokens, *context_tokens]:
        lowered = token.lower()
        if lowered in STOPWORDS:
            continue
        if lowered.isdigit():
            continue
        if lowered not in tokens:
            tokens.append(lowered)
        if len(tokens) >= 12:
            break
    return tokens


def build_search_query(title: str | None, bibliographic_block: str, year: int | None) -> str:
    base = normalize_whitespace(title or bibliographic_block)
    if year is not None and str(year) not in base:
        base = f"{base} {year}"
    return base[:240]


def build_search_url(query: str) -> str:
    return f"https://duckduckgo.com/html/?q={quote_plus(query)}"


def sanitize_filename_component(text: str | None, max_length: int = 80) -> str:
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKD", text)
    normalized = normalized.encode("ascii", "ignore").decode("ascii")
    normalized = re.sub(r"[^A-Za-z0-9._-]+", "-", normalized)
    normalized = re.sub(r"-{2,}", "-", normalized).strip("._-")
    return normalized[:max_length].strip("._-")


def build_output_filename(record: ArticleRecord) -> str:
    parts: list[str] = []
    if record.year is not None:
        parts.append(str(record.year))
    author = sanitize_filename_component(record.first_author_last_name)
    if author:
        parts.append(author)
    title = sanitize_filename_component(record.title, max_length=120)
    if title:
        parts.append(title)
    if not parts:
        parts.append(record.record_hash)
    return "_".join(parts) + ".pdf"


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def atomic_write_text(path: Path, content: str) -> None:
    ensure_parent(path)
    with tempfile.NamedTemporaryFile("w", delete=False, dir=path.parent, encoding="utf-8") as handle:
        handle.write(content)
        temp_path = Path(handle.name)
    temp_path.replace(path)


def atomic_write_bytes(path: Path, content: bytes) -> None:
    ensure_parent(path)
    with tempfile.NamedTemporaryFile("wb", delete=False, dir=path.parent) as handle:
        handle.write(content)
        temp_path = Path(handle.name)
    temp_path.replace(path)


def write_jsonl(path: Path, records: Iterable[ArticleRecord]) -> None:
    lines = [record.model_dump_json() for record in records]
    atomic_write_text(path, "\n".join(lines) + ("\n" if lines else ""))


def load_jsonl(path: Path) -> list[ArticleRecord]:
    records: list[ArticleRecord] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        records.append(ArticleRecord.model_validate_json(line))
    return records


def dump_json(path: Path, payload: dict) -> None:
    atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def prefer_record(candidate: ArticleRecord, existing: ArticleRecord) -> ArticleRecord:
    candidate_score = (
        1 if candidate.source_url else 0,
        1 if candidate.title else 0,
        len(candidate.raw_context),
    )
    existing_score = (
        1 if existing.source_url else 0,
        1 if existing.title else 0,
        len(existing.raw_context),
    )
    return candidate if candidate_score > existing_score else existing


def dedupe_key(record: ArticleRecord) -> str:
    if record.title and record.year:
        return f"title-year::{normalize_dedupe_text(record.title)}::{record.year}"
    if record.source_url:
        return f"url::{normalized_url_key(record.source_url)}"
    return f"bib::{normalize_dedupe_text(record.bibliographic_block)}"
