import os
from pathlib import Path

import pytest

from chat_downloader import pdf_tools
from chat_downloader.models import AuthorNormalizationResult, DocumentAIResult, DocumentRelevanceResult


pytestmark = [
    pytest.mark.gemini_live,
    pytest.mark.skipif(not os.getenv("GEMINI_API_KEY"), reason="GEMINI_API_KEY is not set"),
]

TEST_DATA_DIR = Path(__file__).resolve().parent / "data"
DISARM_PDF = TEST_DATA_DIR / "disarm.pdf"


def test_pdf_tools_metadata_extraction_live() -> None:
    metadata = pdf_tools.extract_pdf_metadata(DISARM_PDF)
    result, usage, call_logs = pdf_tools.analyze_document_with_model(
        pdf_metadata=metadata,
        search_context={"references": [], "sha256": "a" * 64},
    )

    assert isinstance(result, DocumentAIResult)
    assert result.title or result.authors or result.year
    assert usage is not None
    assert call_logs


def test_pdf_tools_author_normalization_live() -> None:
    result, usage, call_logs = pdf_tools.normalize_author_with_model(
        author_candidates=["Quantum Strategy Office", "Alice Example"],
        organization_name="Quantum Strategy Office",
        organization_acronym="QSO",
        search_context={"references": [], "sha256": "a" * 64},
    )

    assert isinstance(result, AuthorNormalizationResult)
    assert result.author_display or result.author_filename_token
    assert usage is not None
    assert call_logs


def test_pdf_tools_relevance_live() -> None:
    metadata = pdf_tools.extract_pdf_metadata(DISARM_PDF)

    result, usage, call_logs, cache = pdf_tools.analyze_pdf_relevance_with_model(
        pdf_path=DISARM_PDF,
        pdf_metadata=metadata,
        search_context={"references": [], "sha256": "b" * 64},
        cached_file_name=None,
        cached_file_uri=None,
    )

    assert isinstance(result, DocumentRelevanceResult)
    assert 1 <= result.relevance_score <= 10
    assert isinstance(result.responsive, bool)
    assert result.relevant_things
    assert usage is not None
    assert call_logs
    assert cache is not None
    assert cache["gemini_file_name"]
    assert cache["gemini_file_uri"]


def test_pdf_tools_relevance_live_returns_structured_output() -> None:
    metadata = pdf_tools.extract_pdf_metadata(DISARM_PDF)
    result, usage, call_logs, _ = pdf_tools.analyze_pdf_relevance_with_model(
        pdf_path=DISARM_PDF,
        pdf_metadata=metadata,
        search_context={"references": [], "sha256": "c" * 64},
        cached_file_name=None,
        cached_file_uri=None,
    )

    assert isinstance(result, DocumentRelevanceResult)
    assert 1 <= result.relevance_score <= 10
    assert isinstance(result.responsive, bool)
    assert usage is not None
    assert call_logs
    assert isinstance(result.relevant_things, list)


def test_pdf_tools_upload_reuse_live() -> None:
    metadata = pdf_tools.extract_pdf_metadata(DISARM_PDF)

    first_result, _, _, first_cache = pdf_tools.analyze_pdf_relevance_with_model(
        pdf_path=DISARM_PDF,
        pdf_metadata=metadata,
        search_context={"references": [], "sha256": "d" * 64},
        cached_file_name=None,
        cached_file_uri=None,
    )
    second_result, _, _, second_cache = pdf_tools.analyze_pdf_relevance_with_model(
        pdf_path=DISARM_PDF,
        pdf_metadata=metadata,
        search_context={"references": [], "sha256": "d" * 64},
        cached_file_name=first_cache["gemini_file_name"],
        cached_file_uri=first_cache["gemini_file_uri"],
    )

    assert isinstance(first_result, DocumentRelevanceResult)
    assert isinstance(second_result, DocumentRelevanceResult)
    assert second_cache["gemini_file_name"]
    assert second_cache["gemini_file_uri"]


def test_pdf_tools_live_contract() -> None:
    metadata = pdf_tools.extract_pdf_metadata(DISARM_PDF)

    ai_result, ai_usage, ai_logs = pdf_tools.analyze_document_with_model(
        pdf_metadata=metadata,
        search_context={"references": [], "sha256": "e" * 64},
    )
    author_result, author_usage, author_logs = pdf_tools.normalize_author_with_model(
        author_candidates=ai_result.authors if ai_result else ["Quantum Strategy Office"],
        organization_name=ai_result.organization_name if ai_result else "Quantum Strategy Office",
        organization_acronym=ai_result.organization_acronym if ai_result else "QSO",
        search_context={"references": [], "sha256": "e" * 64},
    )
    relevance_result, relevance_usage, relevance_logs, cache = pdf_tools.analyze_pdf_relevance_with_model(
        pdf_path=DISARM_PDF,
        pdf_metadata=metadata,
        search_context={"references": [], "sha256": "e" * 64},
        cached_file_name=None,
        cached_file_uri=None,
    )

    assert isinstance(ai_result, DocumentAIResult)
    assert isinstance(author_result, AuthorNormalizationResult)
    assert isinstance(relevance_result, DocumentRelevanceResult)
    assert ai_usage is not None and author_usage is not None and relevance_usage is not None
    assert ai_logs and author_logs and relevance_logs
    assert cache is not None
