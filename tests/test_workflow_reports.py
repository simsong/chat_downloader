from pathlib import Path

from chat_downloader import main as main_module
from chat_downloader.db import Database
from chat_downloader.models import DocumentRelevanceResult, RelevantThing
from chat_downloader.reporting import generate_manual_fetch_html

from .conftest import (
    fake_ai_result,
    fake_author_result,
    fake_relevance_result,
    install_fake_gemini,
    run_main,
    write_chat_fixture,
    write_text_pdf,
)


def test_manual_pdf_ingest_and_analysis_generates_report(monkeypatch, workspace: Path) -> None:
    write_chat_fixture(
        workspace / "chat.json",
        "Quantum Strategy Office (2026). Relevant quantum report for infrastructure migration.",
    )
    write_text_pdf(
        workspace / "downloads" / "Relevant quantum report for infrastructure migration.pdf",
        pages=[["Relevant quantum report for infrastructure migration", "A CRQC could decrypt archived VPN traffic."]],
    )
    install_fake_gemini(
        monkeypatch,
        ai_factory=fake_ai_result,
        author_factory=fake_author_result,
        relevance_factory=lambda: fake_relevance_result(),
    )

    result = run_main(monkeypatch, workspace, "--always-use-ai")

    assert result == 0
    db = Database(workspace / "data" / "chat_downloader.sqlite3")
    document = db.connection().execute("SELECT * FROM documents").fetchone()
    assert document is not None
    assert (workspace / "downloads" / f"{document['sha256']}.pdf").exists()
    assert db.connection().execute("SELECT COUNT(*) FROM document_pdf_metadata").fetchone()[0] == 1
    assert db.connection().execute("SELECT COUNT(*) FROM document_ai_metadata").fetchone()[0] == 1
    assert db.connection().execute("SELECT COUNT(*) FROM document_final_metadata").fetchone()[0] == 1
    assert db.connection().execute("SELECT COUNT(*) FROM reference_record_documents").fetchone()[0] == 1
    assert (workspace / "report" / "report.html").exists()
    assert (workspace / "report" / "report.xlsx").exists()
    report_html = (workspace / "report" / "report.html").read_text(encoding="utf-8")
    assert "Decrypt captured RSA traffic with a CRQC" in report_html
    db.close()


def test_relevance_filtered_report_omits_irrelevant_pdf(monkeypatch, workspace: Path) -> None:
    write_chat_fixture(
        workspace / "chat.json",
        "\n\n".join(
            [
                "Quantum Strategy Office (2026). Relevant quantum report for infrastructure migration.",
                "Policy Office (2026). Irrelevant modernization report for agency operations.",
            ]
        ),
    )
    write_text_pdf(
        workspace / "downloads" / "Relevant quantum report for infrastructure migration.pdf",
        pages=[["Relevant quantum report", "A CRQC could break RSA signatures."]],
    )
    write_text_pdf(
        workspace / "downloads" / "Irrelevant modernization report for agency operations.pdf",
        pages=[["Irrelevant modernization report", "This report discusses staffing and budgeting only."]],
    )

    def relevance_factory(**kwargs):
        pdf_metadata = kwargs["pdf_metadata"]
        if "staffing and budgeting only" in pdf_metadata.extracted_first_pages_text:
            return fake_relevance_result(responsive=False)
        return fake_relevance_result()

    install_fake_gemini(
        monkeypatch,
        ai_factory=fake_ai_result,
        author_factory=fake_author_result,
        relevance_factory=lambda: fake_relevance_result(),
    )
    monkeypatch.setattr(main_module, "analyze_pdf_relevance_with_model", lambda **kwargs: relevance_factory(**kwargs))

    run_main(monkeypatch, workspace, "--always-use-ai")

    report_html = (workspace / "report" / "report.html").read_text(encoding="utf-8")
    assert "Relevant quantum report" in report_html
    assert "Irrelevant modernization report" not in report_html
    assert "<th>Responsive</th>" not in report_html
    assert "<th>Relevance</th>" not in report_html
    assert "<th>Type</th>" not in report_html
    assert "<th>Relevant Things</th>" not in report_html


def test_report_embeds_type_in_title_and_sorts_relevant_things(monkeypatch, workspace: Path) -> None:
    write_chat_fixture(
        workspace / "chat.json",
        "Quantum Strategy Office (2026). Relevant quantum report for infrastructure migration.",
    )
    write_text_pdf(
        workspace / "downloads" / "Relevant quantum report for infrastructure migration.pdf",
        pages=[["Relevant quantum report", "A CRQC could break RSA signatures."]],
    )

    def relevance_factory():
        return (
            DocumentRelevanceResult(
                relevance_score=8,
                responsive=True,
                relevant_things=[
                    RelevantThing(summary="Third page item", page_number=3),
                    RelevantThing(summary="First page item", page_number=1),
                    RelevantThing(summary="No page item", page_number=None),
                ],
                reasoning_notes="Synthetic relevance analysis.",
            ),
            {"prompt_tokens": 12, "candidate_tokens": 6, "total_tokens": 18},
            [],
            {"gemini_file_name": "files/test-upload", "gemini_file_uri": "gs://test-upload.pdf"},
        )

    install_fake_gemini(
        monkeypatch,
        ai_factory=fake_ai_result,
        author_factory=fake_author_result,
        relevance_factory=relevance_factory,
    )

    run_main(monkeypatch, workspace, "--always-use-ai")

    report_html = (workspace / "report" / "report.html").read_text(encoding="utf-8")
    assert "AI Extracted Quantum Report (report)" in report_html
    assert '<tbody class="document-group"' in report_html
    assert 'colspan="4"' in report_html
    assert "#page=1" in report_html
    assert "#page=3" in report_html
    assert "Relevant things" not in report_html
    assert report_html.index("First page item") < report_html.index("Third page item")
    assert report_html.index("Third page item") < report_html.index("No page item")


def test_manual_fetch_queue_contains_unresolved_failures(workspace: Path) -> None:
    db = Database(workspace / "data.sqlite3")
    db.init_schema()
    now = main_module.utc_now_iso()
    chat_text = "Grace Hopper (2026). What CRQCs could do to public key cryptography."
    write_chat_fixture(workspace / "chat.json", chat_text)
    main_module.ingest_chat_export(db, workspace / "chat.json")
    record_hash = db.connection().execute("SELECT record_hash FROM reference_records").fetchone()[0]
    db.insert_download_attempt(
        record_hash=record_hash,
        attempted_url="https://example.test/failure.pdf",
        stage="direct_pdf",
        status="failed",
        failure_type="pdf_download_failed",
        http_status=403,
        content_type="text/html",
        notes="Blocked by test fixture.",
        debug_payload=None,
        now_iso=now,
    )
    db.mark_reference_failure(record_hash, "pdf_download_failed", now)

    generate_manual_fetch_html(db, workspace / "downloads" / "README_manual_fetches.html")

    manual_html = (workspace / "downloads" / "README_manual_fetches.html").read_text(encoding="utf-8")
    assert "https://example.test/failure.pdf" in manual_html
    assert "pdf_download_failed" in manual_html or "Blocked by test fixture." in manual_html
    db.close()


def test_manual_fetch_queue_dedupes_duplicate_urls(workspace: Path) -> None:
    db = Database(workspace / "data.sqlite3")
    db.init_schema()
    now = main_module.utc_now_iso()
    chat_text = "Grace Hopper (2026). What CRQCs could do to public key cryptography."
    write_chat_fixture(workspace / "chat.json", chat_text)
    main_module.ingest_chat_export(db, workspace / "chat.json")
    record_hash = db.connection().execute("SELECT record_hash FROM reference_records").fetchone()[0]

    db.insert_download_attempt(
        record_hash=record_hash,
        attempted_url="https://example.test/duplicate.pdf",
        stage="direct_pdf",
        status="failed",
        failure_type="pdf_download_failed",
        http_status=403,
        content_type="text/html",
        notes="First failure.",
        debug_payload=None,
        now_iso=now,
    )
    db.insert_download_attempt(
        record_hash=record_hash,
        attempted_url="https://example.test/duplicate.pdf",
        stage="direct_pdf",
        status="failed",
        failure_type="pdf_download_failed",
        http_status=403,
        content_type="text/html",
        notes="Second failure.",
        debug_payload=None,
        now_iso=now,
    )
    db.mark_reference_failure(record_hash, "pdf_download_failed", now)

    generate_manual_fetch_html(db, workspace / "downloads" / "README_manual_fetches.html")

    manual_html = (workspace / "downloads" / "README_manual_fetches.html").read_text(encoding="utf-8")
    assert manual_html.count("https://example.test/duplicate.pdf") == 1
    db.close()
