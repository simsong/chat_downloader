import json
from pathlib import Path

from chat_downloader import main as main_module

from .conftest import build_database, write_chat_fixture


def test_ingest_chat_export_loads_reference_rows(workspace: Path) -> None:
    chat_file = workspace / "chat.json"
    write_chat_fixture(
        chat_file,
        "Ada Lovelace (2026). Quantum resilience planning for public infrastructure. https://example.test/quantum-resilience.pdf",
    )
    db = build_database(workspace / "data.sqlite3")

    loaded = main_module.ingest_chat_export(db, chat_file)

    assert loaded == 1
    row = db.connection().execute("SELECT * FROM reference_records").fetchone()
    assert row is not None
    assert row["title"] == "Quantum resilience planning for public infrastructure"
    assert row["year"] == 2026
    assert json.loads(row["authors_json"]) == ["Ada Lovelace"]
    assert db.connection().execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
    db.close()


def test_duplicate_suppression_collapses_repeated_references(workspace: Path) -> None:
    chat_file = workspace / "chat.json"
    write_chat_fixture(
        chat_file,
        "\n\n".join(
            [
                "Ada Lovelace (2026). Quantum resilience planning for public infrastructure. https://example.test/quantum-resilience.pdf",
                "Ada Lovelace (2026). Quantum resilience planning for public infrastructure. https://example.test/quantum-resilience.pdf",
                "Ada Lovelace (2026). Quantum resilience appendix for public infrastructure. https://example.test/alternate-quantum-resilience.pdf",
            ]
        ),
    )
    db = build_database(workspace / "data.sqlite3")

    loaded = main_module.ingest_chat_export(db, chat_file)

    assert loaded == 2
    rows = db.connection().execute(
        "SELECT title, source_url FROM reference_records ORDER BY title"
    ).fetchall()
    assert [(row["title"], row["source_url"]) for row in rows] == [
        (
            "Quantum resilience appendix for public infrastructure",
            "https://example.test/alternate-quantum-resilience.pdf",
        ),
        (
            "Quantum resilience planning for public infrastructure",
            "https://example.test/quantum-resilience.pdf",
        ),
    ]
    db.close()
