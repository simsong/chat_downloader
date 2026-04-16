import json
from pathlib import Path

import httpx
import pytest

from chat_downloader import main as main_module
from chat_downloader import pdf_tools
from chat_downloader.db import Database

from .conftest import (
    fake_ai_result,
    fake_author_result,
    fake_relevance_result,
    install_fake_gemini,
    run_main,
    write_chat_fixture,
    write_text_pdf,
)


def test_human_named_manual_pdf_matching(monkeypatch, workspace: Path) -> None:
    write_chat_fixture(
        workspace / "chat.json",
        "Quantum Strategy Office (2026). Relevant quantum report for infrastructure migration.",
    )
    write_text_pdf(
        workspace / "downloads" / "relevant-quantum-report-infrastructure-migration.pdf",
        pages=[["Relevant quantum report", "A CRQC could decrypt archived VPN traffic."]],
    )
    install_fake_gemini(
        monkeypatch,
        ai_factory=fake_ai_result,
        author_factory=fake_author_result,
        relevance_factory=lambda: fake_relevance_result(),
    )

    run_main(monkeypatch, workspace, "--always-use-ai")

    db = Database(workspace / "data" / "chat_downloader.sqlite3")
    row = db.connection().execute(
        "SELECT discovered_via, notes FROM reference_record_documents"
    ).fetchone()
    assert row is not None
    assert row["discovered_via"] == "manual_file"
    assert "Matched manual filename" in row["notes"]
    db.close()


def test_pdf_metadata_preferred_over_ai_when_useful(monkeypatch, workspace: Path) -> None:
    write_chat_fixture(
        workspace / "chat.json",
        "Alice Example (2026). Metadata Preferred Report for Quantum Migration.",
    )
    write_text_pdf(
        workspace / "downloads" / "Metadata Preferred Report for Quantum Migration.pdf",
        pages=[["Metadata Preferred Report for Quantum Migration", "This report explains migration planning."]],
        title="Metadata Preferred Report for Quantum Migration",
        author="Alice Example",
        subject="Technical report",
    )
    monkeypatch.setattr(main_module, "analyze_pdf_relevance_with_model", lambda **_: fake_relevance_result())
    monkeypatch.setattr(main_module, "analyze_document_with_model", lambda **_: fake_ai_result())
    monkeypatch.setattr(main_module, "normalize_author_with_model", lambda **_: fake_author_result())

    run_main(monkeypatch, workspace)

    db = Database(workspace / "data" / "chat_downloader.sqlite3")
    final_row = db.connection().execute("SELECT * FROM document_final_metadata").fetchone()
    ai_row = db.connection().execute("SELECT * FROM document_ai_metadata").fetchone()
    assert final_row is not None
    assert final_row["title"] == "Metadata Preferred Report for Quantum Migration"
    assert json.loads(final_row["authors_json"]) == ["Alice Example"]
    assert ai_row is not None
    assert ai_row["title_ai"] is None
    db.close()


def test_pdf_creation_date_year_beats_ai_year() -> None:
    pdf_metadata = pdf_tools.PDFMetadata(
        title_pdf="Military and Security Dimensions of Quantum Technologies",
        authors_pdf=["SIPRI"],
        year_pdf=2025,
        creation_date_pdf="D:20250702090000Z",
        modification_date_pdf="D:20250702090000Z",
        document_type_pdf="journal article",
        metadata_raw={
            "/CreationDate": "D:20250702090000Z",
            "/ModDate": "D:20250702090000Z",
        },
        metadata_quality="partial",
        extracted_first_pages_text="",
    )
    ai_result = pdf_tools.DocumentAIResult(
        title="Military and Security Dimensions of Quantum Technologies",
        authors=["Krelina"],
        year=1966,
        document_type="journal article",
        confidence=0.8,
    )

    final_metadata = pdf_tools.choose_final_metadata(
        pdf_metadata=pdf_metadata,
        ai_result=ai_result,
        author_result=None,
        always_use_ai=True,
    )

    assert final_metadata.year == 2025


class _FakeUsage:
    prompt_token_count = 3
    candidates_token_count = 2
    total_token_count = 5


class _FakeResponse:
    def __init__(self, text: str) -> None:
        self.text = text
        self.usage_metadata = _FakeUsage()
        self.model_version = "fake-model"


class _FakeRemoteFile:
    def __init__(self, name: str, uri: str) -> None:
        self.name = name
        self.uri = uri
        self.state = type("State", (), {"name": "ACTIVE"})()


class _FakeFiles:
    def __init__(self) -> None:
        self.upload_count = 0
        self.remote_file = _FakeRemoteFile("files/1", "gs://upload-1.pdf")

    def get(self, *, name: str):
        return self.remote_file

    def upload(self, *, file: str):
        self.upload_count += 1
        self.remote_file = _FakeRemoteFile(f"files/{self.upload_count}", f"gs://upload-{self.upload_count}.pdf")
        return self.remote_file


class _FakeModels:
    def generate_content(self, **kwargs):
        _ = kwargs
        return _FakeResponse(
            json.dumps(
                {
                    "relevance_score": 8,
                    "responsive": True,
                    "relevant_things": [{"summary": "Decrypt captured RSA traffic with a CRQC", "page_number": 1}],
                    "reasoning_notes": "Fake Gemini response.",
                }
            )
        )


class _FakeClient:
    def __init__(self) -> None:
        self.files = _FakeFiles()
        self.models = _FakeModels()


def test_gemini_upload_reuse(monkeypatch, workspace: Path) -> None:
    pdf_path = workspace / "minimal.pdf"
    write_text_pdf(
        pdf_path,
        pages=[["Minimal relevant PDF", "A CRQC could decrypt archived VPN traffic."]],
        title="Minimal relevant PDF",
        author="Alice Example",
    )
    fake_client = _FakeClient()
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(pdf_tools, "_build_client", lambda: fake_client)

    pdf_metadata = pdf_tools.extract_pdf_metadata(pdf_path)
    first_result, _, _, cache = pdf_tools.analyze_pdf_relevance_with_model(
        pdf_path=pdf_path,
        pdf_metadata=pdf_metadata,
        search_context={"references": [], "sha256": "a" * 64},
        cached_file_name=None,
        cached_file_uri=None,
        model="fake-model",
    )
    second_result, _, _, second_cache = pdf_tools.analyze_pdf_relevance_with_model(
        pdf_path=pdf_path,
        pdf_metadata=pdf_metadata,
        search_context={"references": [], "sha256": "a" * 64},
        cached_file_name=cache["gemini_file_name"],
        cached_file_uri=cache["gemini_file_uri"],
        model="fake-model",
    )

    assert first_result is not None and second_result is not None
    assert fake_client.files.upload_count == 1
    assert second_cache["gemini_file_name"] == cache["gemini_file_name"]


class _FlakyFakeFiles:
    def __init__(self) -> None:
        self.upload_count = 0
        self.remote_file = _FakeRemoteFile("files/1", "gs://upload-1.pdf")

    def get(self, *, name: str):
        return self.remote_file

    def upload(self, *, file: str):
        _ = file
        self.upload_count += 1
        if self.upload_count == 1:
            raise httpx.ReadError("[SSL: SSLV3_ALERT_BAD_RECORD_MAC] ssl/tls alert bad record mac")
        self.remote_file = _FakeRemoteFile(f"files/{self.upload_count}", f"gs://upload-{self.upload_count}.pdf")
        return self.remote_file


class _FlakyFakeClient:
    def __init__(self) -> None:
        self.files = _FlakyFakeFiles()
        self.models = _FakeModels()


def test_gemini_upload_retries_transient_read_error(monkeypatch, workspace: Path) -> None:
    pdf_path = workspace / "retry.pdf"
    write_text_pdf(
        pdf_path,
        pages=[["Retry relevant PDF", "A CRQC could decrypt archived VPN traffic."]],
        title="Retry relevant PDF",
        author="Alice Example",
    )
    fake_client = _FlakyFakeClient()
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(pdf_tools, "_build_client", lambda: fake_client)

    pdf_metadata = pdf_tools.extract_pdf_metadata(pdf_path)
    result, usage, call_logs, cache = pdf_tools.analyze_pdf_relevance_with_model(
        pdf_path=pdf_path,
        pdf_metadata=pdf_metadata,
        search_context={"references": [], "sha256": "f" * 64},
        cached_file_name=None,
        cached_file_uri=None,
        model="fake-model",
    )

    assert result is not None
    assert usage is not None
    assert cache is not None
    assert fake_client.files.upload_count == 2
    upload_logs = [entry for entry in call_logs if entry["call_type"] == "relevance_file_upload"]
    assert [entry["status"] for entry in upload_logs] == ["failed", "success"]


@pytest.mark.slow
def test_browser_fallback_ordering(monkeypatch, workspace: Path) -> None:
    db = Database(workspace / "data.sqlite3")
    db.init_schema()
    args = type(
        "Args",
        (),
        {"show_browser": False},
    )()
    monkeypatch.setattr(
        main_module,
        "_try_download_pdf_browser",
        lambda *_, **__: {
            "result": "not_pdf",
            "body": None,
            "resolved_url": "http://browser.test/fallback",
            "http_status": 200,
            "content_type": "text/html",
        },
    )
    with main_module.httpx.Client(timeout=2.0, follow_redirects=True) as client:
        result = main_module.fetch_pdf_with_fallback(
            db,
            record_hash=None,
            client=client,
            url="http://127.0.0.1:9/no-server.pdf",
            stage="direct_pdf",
            args=args,
        )

    assert result is None
    rows = db.connection().execute(
        "SELECT fetch_method, result FROM url_fetch_log ORDER BY id"
    ).fetchall()
    assert [tuple(row) for row in rows][:3] == [
        ("httpx", "exception"),
        ("httpx", "exception"),
        ("browser", "not_pdf"),
    ]
    db.close()
