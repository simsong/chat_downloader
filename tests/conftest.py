import io
import json
import sys
import argparse
import contextlib
import http.server
from pathlib import Path
from typing import Any
import socketserver
import threading

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = PROJECT_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from chat_downloader.models import (  # noqa: E402
    AuthorNormalizationResult,
    DocumentAIResult,
    DocumentRelevanceResult,
    RelevantThing,
)
from chat_downloader import main as main_module  # noqa: E402
from chat_downloader.db import Database  # noqa: E402


def _pdf_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def write_text_pdf(
    path: Path,
    *,
    pages: list[list[str]],
    title: str | None = None,
    author: str | None = None,
    subject: str | None = None,
) -> None:
    font_obj = 3 + 2 * len(pages)
    info_obj = font_obj + 1
    objects: list[bytes] = []
    page_refs = " ".join(f"{3 + 2 * index} 0 R" for index in range(len(pages)))
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{page_refs}] /Count {len(pages)} >>".encode("utf-8"))

    for index, lines in enumerate(pages):
        page_obj = 3 + 2 * index
        content_obj = page_obj + 1
        _ = page_obj
        stream_lines = ["BT", "/F1 12 Tf", "72 720 Td"]
        first = True
        for line in lines:
            if not first:
                stream_lines.append("0 -18 Td")
            first = False
            stream_lines.append(f"({_pdf_escape(line)}) Tj")
        stream_lines.append("ET")
        stream_text = "\n".join(stream_lines).encode("utf-8")
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 {font_obj} 0 R >> >> /Contents {content_obj} 0 R >>".encode(
                "utf-8"
            )
        )
        objects.append(
            b"<< /Length "
            + str(len(stream_text)).encode("ascii")
            + b" >>\nstream\n"
            + stream_text
            + b"\nendstream"
        )

    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    info_parts: list[str] = []
    if title:
        info_parts.append(f"/Title ({_pdf_escape(title)})")
    if author:
        info_parts.append(f"/Author ({_pdf_escape(author)})")
    if subject:
        info_parts.append(f"/Subject ({_pdf_escape(subject)})")
    objects.append(("<< " + " ".join(info_parts) + " >>").encode("utf-8") if info_parts else b"<< >>")

    buffer = io.BytesIO()
    buffer.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for number, obj in enumerate(objects, start=1):
        offsets.append(buffer.tell())
        buffer.write(f"{number} 0 obj\n".encode("ascii"))
        buffer.write(obj)
        buffer.write(b"\nendobj\n")

    xref_offset = buffer.tell()
    buffer.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buffer.write(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        buffer.write(f"{offset:010d} 00000 n \n".encode("ascii"))
    buffer.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info {info_obj} 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode(
            "ascii"
        )
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buffer.getvalue())


def write_chat_fixture(path: Path, response_text: str) -> None:
    payload = {
        "metadata": {"source": "pytest"},
        "messages": [
            {"role": "User", "say": "Find literature."},
            {"role": "Response", "say": response_text},
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def build_database(path: Path) -> Database:
    db = Database(path)
    db.init_schema()
    return db


def make_args(workspace: Path, **overrides: Any) -> argparse.Namespace:
    values = {
        "chat_file": workspace / "chat.json",
        "database": workspace / "data" / "chat_downloader.sqlite3",
        "downloads_dir": workspace / "downloads",
        "report_dir": workspace / "report",
        "manual_dir": workspace / "downloads",
        "log_file": workspace / "logs" / "main.log",
        "timeout": 5.0,
        "workers": 2,
        "limit": None,
        "force": False,
        "show_browser": False,
        "always_use_ai": False,
        "no_gemini": False,
        "model": "test-model",
        "debug": False,
        "verbose": False,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def install_fake_gemini(
    monkeypatch: pytest.MonkeyPatch,
    *,
    ai_factory,
    author_factory,
    relevance_factory,
) -> None:
    monkeypatch.setattr(main_module, "analyze_document_with_model", lambda **_: ai_factory())
    monkeypatch.setattr(main_module, "normalize_author_with_model", lambda **_: author_factory())
    monkeypatch.setattr(main_module, "analyze_pdf_relevance_with_model", lambda **_: relevance_factory())


def run_main(monkeypatch: pytest.MonkeyPatch, workspace: Path, *args: str) -> int:
    monkeypatch.chdir(workspace)
    if "--no-gemini" not in args:
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    argv = ["main", *args]
    monkeypatch.setattr(sys, "argv", argv)
    return main_module.main()


@contextlib.contextmanager
def serve_static(mapping: dict[str, tuple[int, dict[str, str], bytes]]):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            status, headers, body = mapping.get(self.path, (404, {"Content-Type": "text/plain"}, b"not found"))
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A003
            return

    with socketserver.TCPServer(("127.0.0.1", 0), Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        host, port = httpd.server_address
        try:
            yield f"http://{host}:{port}"
        finally:
            httpd.shutdown()
            thread.join(timeout=5)


def fake_ai_result() -> tuple[DocumentAIResult, dict[str, Any], list[dict[str, Any]]]:
    return (
        DocumentAIResult(
            title="AI Extracted Quantum Report",
            authors=["Quantum Strategy Office"],
            year=2026,
            document_type="report",
            organization_name="Quantum Strategy Office",
            organization_acronym="QSO",
            author_token="QSO",
            confidence=0.91,
            reasoning_notes="Synthetic metadata for test coverage.",
        ),
        {"prompt_tokens": 10, "candidate_tokens": 5, "total_tokens": 15},
        [
            {
                "call_type": "metadata_extraction",
                "model_name": "test-model",
                "attempt_number": 1,
                "status": "success",
                "error_text": None,
                "prompt_json": {"prompt": "test"},
                "response_json": {"response_text": "{}"},
                "prompt_tokens": 10,
                "candidate_tokens": 5,
                "total_tokens": 15,
                "input_cost_usd": 0.0,
                "output_cost_usd": 0.0,
                "total_cost_usd": 0.0,
                "pricing_snapshot": {"model_name": "test-model"},
            }
        ],
    )


def fake_author_result() -> tuple[AuthorNormalizationResult, dict[str, Any], list[dict[str, Any]]]:
    return (
        AuthorNormalizationResult(
            author_display="QSO",
            author_filename_token="QSO",
            organization_name="Quantum Strategy Office",
            organization_acronym="QSO",
            reasoning_notes="Synthetic author normalization.",
        ),
        {"prompt_tokens": 4, "candidate_tokens": 2, "total_tokens": 6},
        [
            {
                "call_type": "author_normalization",
                "model_name": "test-model",
                "attempt_number": 1,
                "status": "success",
                "error_text": None,
                "prompt_json": {"prompt": "test"},
                "response_json": {"response_text": "{}"},
                "prompt_tokens": 4,
                "candidate_tokens": 2,
                "total_tokens": 6,
                "input_cost_usd": 0.0,
                "output_cost_usd": 0.0,
                "total_cost_usd": 0.0,
                "pricing_snapshot": {"model_name": "test-model"},
            }
        ],
    )


def fake_relevance_result(
    *,
    responsive: bool = True,
    relevant_summary: str = "Decrypt captured RSA traffic with a CRQC",
) -> tuple[DocumentRelevanceResult, dict[str, Any], list[dict[str, Any]], dict[str, str | None]]:
    relevant_things = [RelevantThing(summary=relevant_summary, page_number=1)] if responsive else []
    return (
        DocumentRelevanceResult(
            relevance_score=8 if responsive else 2,
            responsive=responsive,
            relevant_things=relevant_things,
            reasoning_notes="Synthetic relevance analysis.",
        ),
        {"prompt_tokens": 12, "candidate_tokens": 6, "total_tokens": 18},
        [
            {
                "call_type": "relevance_analysis",
                "model_name": "test-model",
                "attempt_number": 1,
                "status": "success",
                "error_text": None,
                "prompt_json": {"prompt": "test"},
                "response_json": {"response_text": "{}"},
                "prompt_tokens": 12,
                "candidate_tokens": 6,
                "total_tokens": 18,
                "input_cost_usd": 0.0,
                "output_cost_usd": 0.0,
                "total_cost_usd": 0.0,
                "pricing_snapshot": {"model_name": "test-model"},
            }
        ],
        {"gemini_file_name": "files/test-upload", "gemini_file_uri": "gs://test-upload.pdf"},
    )


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return tmp_path
