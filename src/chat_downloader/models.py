from __future__ import annotations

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
    download_notes: str | None = None
    saved_pdf_path: str | None = None
    rendered_from_html: bool = False
    page_title: str | None = None
    metadata_path: str | None = None
