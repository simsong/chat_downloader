from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


DownloadStatus = Literal[
    "pending",
    "downloaded_pdf",
    "rendered_html",
    "skipped_missing_url",
    "failed",
    "already_exists",
]

FailureType = Literal[
    "none",
    "missing_url",
    "google_search_failed",
    "google_search_no_result",
    "google_search_no_pdf",
    "landing_page_no_pdf",
    "search_timeout",
    "search_no_result",
    "search_invalid_result",
    "browser_search_failed",
    "invalid_url",
    "pdf_download_failed",
    "http_error",
    "timeout",
    "network_error",
    "render_failed",
    "worker_exception",
    "unknown",
]


class ArticleRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_url: str | None = None
    source_url_kind: Literal["explicit", "derived", "search"] | None = None
    search_query: str | None = None
    resolved_url: str | None = None
    bibliographic_block: str
    title: str | None = None
    year: int | None = None
    likely_search_terms: list[str] = Field(default_factory=list)
    authors: list[str] = Field(default_factory=list)
    first_author_last_name: str | None = None
    raw_context: str
    source_message_index: int
    record_hash: str
    download_status: DownloadStatus = "pending"
    failure_type: FailureType = "none"
    download_notes: str | None = None
    saved_pdf_path: str | None = None
    rendered_from_html: bool = False
    page_title: str | None = None
    metadata_path: str | None = None
    attempt_count: int = 0


class PDFMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title_pdf: str | None = None
    authors_pdf: list[str] = Field(default_factory=list)
    year_pdf: int | None = None
    creation_date_pdf: str | None = None
    modification_date_pdf: str | None = None
    document_type_pdf: str | None = None
    subject_pdf: str | None = None
    creator_pdf: str | None = None
    producer_pdf: str | None = None
    metadata_raw: dict[str, str] = Field(default_factory=dict)
    metadata_quality: Literal["useful", "partial", "junk", "missing"] = "missing"
    extracted_first_pages_text: str = ""


class AuthorNormalizationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    author_display: str | None = None
    author_filename_token: str | None = None
    organization_name: str | None = None
    organization_acronym: str | None = None
    reasoning_notes: str | None = None


class DocumentAIResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    document_type: str | None = None
    organization_name: str | None = None
    organization_acronym: str | None = None
    author_token: str | None = None
    confidence: float = 0.0
    reasoning_notes: str | None = None


class RelevantThing(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    page_number: int | None = None


class DocumentRelevanceResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    relevance_score: int = 1
    responsive: bool = False
    relevant_things: list[RelevantThing] = Field(default_factory=list)
    reasoning_notes: str | None = None


class DocumentFinalMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    document_type: str | None = None
    author_display: str | None = None
    author_filename_token: str | None = None
    organization_name: str | None = None
    organization_acronym: str | None = None
    selection_reason: str | None = None
    confidence: float | None = None
    reasoning_notes: str | None = None
