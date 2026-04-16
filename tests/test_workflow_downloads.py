from pathlib import Path

import pytest

from chat_downloader import main as main_module
from chat_downloader.db import Database

from .conftest import (
    fake_ai_result,
    fake_author_result,
    fake_relevance_result,
    make_args,
    serve_static,
    write_chat_fixture,
    write_text_pdf,
)


@pytest.mark.slow
def test_search_result_to_landing_page_pdf_discovery(monkeypatch, workspace: Path) -> None:
    write_chat_fixture(
        workspace / "chat.json",
        "Grace Hopper (2026). What CRQCs could do to public key cryptography.",
    )
    db = Database(workspace / "data.sqlite3")
    db.init_schema()
    main_module.ingest_chat_export(db, workspace / "chat.json")
    row = db.connection().execute("SELECT * FROM reference_records").fetchone()
    assert row is not None

    pdf_path = workspace / "fixture.pdf"
    write_text_pdf(
        pdf_path,
        pages=[["CRQC actions", "A CRQC could decrypt RSA-protected traffic."]],
        title="CRQC actions",
        author="Grace Hopper",
    )
    pdf_bytes = pdf_path.read_bytes()
    html = b"<html><body><a href='/found.pdf'>Download PDF</a></body></html>"

    with serve_static(
        {
            "/landing.html": (200, {"Content-Type": "text/html; charset=utf-8"}, html),
            "/found.pdf": (200, {"Content-Type": "application/pdf"}, pdf_bytes),
        }
    ) as base_url:
        monkeypatch.setattr(
            main_module,
            "resolve_google_search_results",
            lambda client, query: [
                {"url": f"{base_url}/landing.html", "title": "Landing", "snippet": "Test landing page"}
            ],
        )
        monkeypatch.setattr(
            main_module,
            "_try_download_pdf_browser",
            lambda *_, **__: {
                "result": "not_pdf",
                "body": None,
                "resolved_url": f"{base_url}/landing.html",
                "http_status": 200,
                "content_type": "text/html",
            },
        )
        monkeypatch.setattr(main_module, "analyze_document_with_model", lambda **_: fake_ai_result())
        monkeypatch.setattr(main_module, "normalize_author_with_model", lambda **_: fake_author_result())
        monkeypatch.setattr(main_module, "analyze_pdf_relevance_with_model", lambda **_: fake_relevance_result())

        args = make_args(workspace, timeout=5.0, always_use_ai=True)
        main_module.process_search_reference_record(db, row, args)

    linked = db.connection().execute("SELECT * FROM reference_record_documents").fetchone()
    assert linked is not None
    document = db.connection().execute("SELECT * FROM documents").fetchone()
    assert document is not None
    assert Path(document["storage_path"]).exists()
    db.close()
