from pathlib import Path

import pytest

from chat_downloader import main as main_module
from chat_downloader.db import Database

from .conftest import (
    build_database,
    fake_ai_result,
    fake_author_result,
    fake_relevance_result,
    install_fake_gemini,
    run_main,
    write_chat_fixture,
    write_text_pdf,
)


def test_rerun_idempotency(monkeypatch, workspace: Path) -> None:
    write_chat_fixture(
        workspace / "chat.json",
        "Quantum Strategy Office (2026). Relevant quantum report for infrastructure migration.",
    )
    write_text_pdf(
        workspace / "downloads" / "Relevant quantum report for infrastructure migration.pdf",
        pages=[["Relevant quantum report", "A CRQC could decrypt archived VPN traffic."]],
    )
    install_fake_gemini(
        monkeypatch,
        ai_factory=fake_ai_result,
        author_factory=fake_author_result,
        relevance_factory=lambda: fake_relevance_result(),
    )

    run_main(monkeypatch, workspace, "--always-use-ai")
    run_main(monkeypatch, workspace, "--always-use-ai")

    db = Database(workspace / "data" / "chat_downloader.sqlite3")
    assert db.connection().execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
    assert db.connection().execute("SELECT COUNT(*) FROM reference_record_documents").fetchone()[0] == 1
    assert len(list((workspace / "downloads").glob("*.pdf"))) == 1
    db.close()


def test_missing_file_reconciliation_removes_stale_document(workspace: Path) -> None:
    db = build_database(workspace / "data.sqlite3")
    write_chat_fixture(
        workspace / "chat.json",
        "Quantum Strategy Office (2026). Relevant quantum report for infrastructure migration.",
    )
    main_module.ingest_chat_export(db, workspace / "chat.json")
    record_hash = db.connection().execute("SELECT record_hash FROM reference_records").fetchone()[0]
    now = main_module.utc_now_iso()
    missing_path = workspace / "downloads" / "missing.pdf"
    db.upsert_document(
        sha256="a" * 64,
        md5="b" * 32,
        file_size_bytes=123,
        storage_path=str(missing_path),
        page_count=1,
        discovered_at=now,
        first_source_url="https://example.test/missing.pdf",
        content_type="application/pdf",
        original_filename="missing.pdf",
        ingest_source="test",
    )
    db.link_reference_to_document(
        record_hash=record_hash,
        sha256="a" * 64,
        discovered_via="manual_file",
        source_url=None,
        resolved_url=None,
        search_rank=None,
        notes="Seeded stale record.",
        now_iso=now,
    )

    removed = main_module.reconcile_missing_downloads(db)

    assert removed == 1
    assert db.connection().execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
    row = db.connection().execute("SELECT resolution_state FROM reference_records").fetchone()
    assert row["resolution_state"] == "unresolved"
    db.close()


def test_keyboard_interrupt_still_writes_reports(monkeypatch, workspace: Path) -> None:
    write_chat_fixture(
        workspace / "chat.json",
        "Quantum Strategy Office (2026). Relevant quantum report for infrastructure migration.",
    )
    called: list[str] = []
    printed: list[str] = []

    monkeypatch.setattr(main_module, "scan_downloads_dir", lambda *_args, **_kwargs: (_ for _ in ()).throw(KeyboardInterrupt()))
    monkeypatch.setattr(main_module, "generate_manual_fetch_html", lambda *_args, **_kwargs: called.append("manual"))
    monkeypatch.setattr(main_module, "generate_report", lambda *_args, **_kwargs: called.append("report"))
    monkeypatch.setattr(main_module.logging, "shutdown", lambda: None)
    monkeypatch.setattr("builtins.print", lambda *args, **kwargs: printed.append(" ".join(str(item) for item in args)))
    monkeypatch.setattr(main_module.os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))

    with pytest.raises(SystemExit) as exc_info:
        run_main(monkeypatch, workspace)

    assert exc_info.value.code == 130
    assert called == ["manual", "report"]
    assert printed
    assert "generated output files" in printed[0].lower()


def test_scan_downloads_dir_skips_cached_documents_before_queueing(monkeypatch, workspace: Path) -> None:
    write_text_pdf(
        workspace / "downloads" / "Cached report.pdf",
        pages=[["Cached report", "A CRQC could decrypt archived VPN traffic."]],
        title="Cached report",
        author="Alice Example",
    )
    db = build_database(workspace / "data.sqlite3")
    document = main_module.ingest_existing_pdf_file(
        db,
        path=workspace / "downloads" / "Cached report.pdf",
        downloads_dir=workspace / "downloads",
        ingest_source="existing_download",
    )
    now = main_module.utc_now_iso()
    db.upsert_ai_metadata(
        document.sha256,
        {
            "model_name": "test-model",
            "authors_ai": [],
            "relevance": {"relevance_score": 8, "responsive": True, "relevant_things": [{"summary": "Cached item", "page_number": 1}]},
        },
        now,
    )
    db.upsert_final_metadata(
        document.sha256,
        {
            "title": "Cached report",
            "authors": ["Alice Example"],
            "year": 2026,
            "document_type": "report",
        },
        now,
    )

    queued: list[str] = []

    class _FakeExecutor:
        def __init__(self, *args, **kwargs):
            _ = args, kwargs

        def submit(self, fn, *args, **kwargs):
            _ = fn, args, kwargs
            raise AssertionError("Cached document should not be queued for analysis")

        def shutdown(self, **kwargs):
            _ = kwargs

    monkeypatch.setattr(main_module.concurrent.futures, "ThreadPoolExecutor", _FakeExecutor)
    monkeypatch.setattr(main_module, "process_document_sha256", lambda *args, **kwargs: queued.append("queued"))

    args = type(
        "Args",
        (),
        {
            "downloads_dir": workspace / "downloads",
            "database": workspace / "data.sqlite3",
            "workers": 2,
            "force": False,
            "always_use_ai": False,
            "model": "test-model",
            "debug": False,
        },
    )()

    main_module.scan_downloads_dir(db, args)

    assert queued == []
    db.close()


def test_no_gemini_mode_uses_local_processing_only(monkeypatch, workspace: Path) -> None:
    write_chat_fixture(
        workspace / "chat.json",
        "Alice Example (2026). Local-only processing report.",
    )
    write_text_pdf(
        workspace / "downloads" / "Local-only processing report.pdf",
        pages=[["Local-only processing report", "Pure PDF metadata should be enough for this run."]],
        title="Local-only processing report",
        author="Alice Example",
        subject="Technical report",
    )
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(main_module, "analyze_document_with_model", lambda **_: (_ for _ in ()).throw(AssertionError("Gemini metadata call should not run")))
    monkeypatch.setattr(main_module, "normalize_author_with_model", lambda **_: (_ for _ in ()).throw(AssertionError("Gemini author call should not run")))
    monkeypatch.setattr(main_module, "analyze_pdf_relevance_with_model", lambda **_: (_ for _ in ()).throw(AssertionError("Gemini relevance call should not run")))

    result = run_main(monkeypatch, workspace, "--no-gemini")

    assert result == 0
    db = Database(workspace / "data" / "chat_downloader.sqlite3")
    pdf_row = db.connection().execute("SELECT * FROM document_pdf_metadata").fetchone()
    final_row = db.connection().execute("SELECT * FROM document_final_metadata").fetchone()
    ai_row = db.connection().execute("SELECT * FROM document_ai_metadata").fetchone()
    assert pdf_row is not None
    assert final_row is not None
    assert ai_row is None
    assert final_row["title"] == "Local-only processing report"
    db.close()
