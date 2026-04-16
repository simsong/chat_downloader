from pathlib import Path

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
