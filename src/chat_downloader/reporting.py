import html
import json
import shutil
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

from .constants import REPORT_RELEVANT_THINGS_COLSPAN, REPORT_TEMPLATE_NAME
from .db import Database
from .utils import ensure_parent, sanitize_filename_component


def _safe_display(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "; ".join(str(item) for item in value if item)
    return str(value)


def _excel_safe(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        return ILLEGAL_CHARACTERS_RE.sub("", value)
    return value


def _parse_json_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, list):
        return [str(item) for item in value if item]
    try:
        payload = json.loads(value)
    except Exception:  # noqa: BLE001
        return []
    if isinstance(payload, list):
        return [str(item) for item in payload if item]
    return []


def _parse_json_object(value: Any) -> dict[str, Any]:
    if not value:
        return {}
    if isinstance(value, dict):
        return value
    try:
        payload = json.loads(value)
    except Exception:  # noqa: BLE001
        return {}
    if isinstance(payload, dict):
        return payload
    return {}


def _sorted_relevant_things(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        items,
        key=lambda item: (
            item.get("page_number") is None,
            item.get("page_number") if isinstance(item.get("page_number"), int) else 10**9,
            str(item.get("summary", "")).lower(),
        ),
    )


def _document_filename(row: dict[str, Any]) -> str:
    parts: list[str] = []
    if row.get("year"):
        parts.append(str(row["year"]))
    author_token = sanitize_filename_component(row.get("author_filename_token") or row.get("author_display"))
    if author_token:
        parts.append(author_token)
    title = sanitize_filename_component(row.get("title"), max_length=120)
    if title:
        parts.append(title)
    if not parts:
        parts.append(row["sha256"][:16])
    return "_".join(parts) + ".pdf"


def _copy_for_report(source: Path, target: Path) -> None:
    ensure_parent(target)
    if target.exists():
        return
    shutil.copy2(source, target)


def _report_template_environment() -> Environment:
    return Environment(
        loader=FileSystemLoader(Path(__file__).parent / "templates"),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )


def generate_manual_fetch_html(db: Database, output_path: Path) -> None:
    rows = [dict(row) for row in db.manual_fetch_rows()]
    seen_urls: set[str] = set()
    lines = [
        "<!doctype html>",
        "<html><head><meta charset='utf-8'><title>Manual Fetch Queue</title></head><body>",
        "<h1>Manual Fetch Queue</h1>",
        "<p>These references or source URLs still need manual attention.</p>",
        "<ul>",
    ]
    for row in rows:
        target = row.get("attempted_url") or ""
        if target:
            if target in seen_urls:
                continue
            seen_urls.add(target)
        title = row.get("title") or row.get("search_query") or row.get("record_hash")
        note = row.get("notes") or row.get("failure_type") or row.get("last_failure_type") or "unresolved"
        if target:
            link = f"<a href='{html.escape(target)}' target='_blank' rel='noopener noreferrer'>{html.escape(title)}</a>"
        else:
            link = html.escape(title)
        lines.append(
            "<li>"
            f"{link}<br>"
            f"<small>record={html.escape(row['record_hash'])} | status={html.escape(note)}</small>"
            "</li>"
        )
    lines.extend(["</ul>", "</body></html>"])
    ensure_parent(output_path)
    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def generate_report(db: Database, report_dir: Path) -> None:
    report_dir.mkdir(parents=True, exist_ok=True)
    files_dir = report_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    rows = [dict(row) for row in db.report_rows()]
    filtered_rows: list[dict[str, Any]] = []
    for row in rows:
        relevance = _parse_json_object(row.get("relevance_json"))
        relevant_things = relevance.get("relevant_things")
        if relevance.get("responsive") is not True:
            continue
        if not isinstance(relevant_things, list) or not relevant_things:
            continue
        row["relevance"] = relevance
        row["relevant_things"] = _sorted_relevant_things(relevant_things)
        filtered_rows.append(row)
    rows = filtered_rows
    used_names: set[str] = set()
    linked_files: dict[str, str] = {}
    for row in rows:
        source = Path(row["storage_path"])
        if not source.exists():
            continue
        filename = _document_filename(row)
        if filename in used_names:
            filename = filename[:-4] + f"__{row['sha256'][:8]}.pdf"
        used_names.add(filename)
        target = files_dir / filename
        _copy_for_report(source, target)
        linked_files[row["sha256"]] = f"files/{filename}"

    usage = db.gemini_call_summary()
    median_duration_ms = usage.get("median_duration_ms")
    median_duration_display = (
        f"{median_duration_ms / 1000:.2f}s median query time"
        if isinstance(median_duration_ms, (int, float))
        else "n/a median query time"
    )
    display_rows: list[dict[str, Any]] = []
    for row in rows:
        link = linked_files.get(row["sha256"])
        title_text = row.get("title") or row.get("title_pdf") or row.get("title_ai") or "Untitled document"
        document_type = row.get("document_type")
        if document_type:
            title_text = f"{title_text} ({document_type})"
        relevant_items: list[dict[str, Any]] = []
        for item in row.get("relevant_things", []):
            summary = str(item.get("summary", "")).strip()
            if not summary:
                continue
            page_number = item.get("page_number")
            relevant_items.append(
                {
                    "summary": summary,
                    "page_number": page_number if isinstance(page_number, int) else None,
                    "page_href": f"{link}#page={page_number}" if isinstance(page_number, int) and link else None,
                }
            )
        display_rows.append(
            {
                "sha256": row["sha256"],
                "title_text": title_text,
                "title_href": link,
                "author_display": _safe_display(row.get("author_display") or _parse_json_list(row.get("authors_json"))),
                "year": _safe_display(row.get("year")),
                "page_count": _safe_display(row.get("page_count")),
                "reasoning_notes": _safe_display(row.get("relevance", {}).get("reasoning_notes") or row.get("reasoning_notes")),
                "relevant_things": relevant_items,
            }
        )
    references = [
        {
            "display_title": row.get("reference_title") or row.get("search_query") or row["record_hash"],
            "document_title": row.get("title") or "Linked document",
            "document_href": linked_files.get(row["sha256"]),
            "discovered_via": row.get("discovered_via") or "",
        }
        for row in (dict(item) for item in db.reference_to_document_rows())
        if linked_files.get(row["sha256"])
    ]
    template = _report_template_environment().get_template(REPORT_TEMPLATE_NAME)
    rendered_html = template.render(
        usage=usage,
        median_duration_display=median_duration_display,
        row_count=len(display_rows),
        rows=display_rows,
        references=references,
        relevant_things_colspan=REPORT_RELEVANT_THINGS_COLSPAN,
    )
    (report_dir / "report.html").write_text(rendered_html.rstrip() + "\n", encoding="utf-8")

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Documents"
    headers = [
        "title",
        "title_pdf",
        "title_ai",
        "authors",
        "authors_pdf",
        "authors_ai",
        "year",
        "year_pdf",
        "year_ai",
        "document_type",
        "document_type_pdf",
        "document_type_ai",
        "page_count",
        "md5",
        "relevance_score",
        "responsive",
        "relevant_things",
        "reasoning_notes",
    ]
    sheet.append([_excel_safe(header) for header in headers])
    for row in rows:
        relevance = row.get("relevance", {})
        relevant_things_text = " | ".join(
            (
                f"p. {item.get('page_number')}: {item.get('summary')}"
                if item.get("page_number")
                else str(item.get("summary", ""))
            )
            for item in row.get("relevant_things", [])
            if item.get("summary")
        )
        sheet.append(
            [
                _excel_safe(row.get("title")),
                _excel_safe(row.get("title_pdf")),
                _excel_safe(row.get("title_ai")),
                _excel_safe("; ".join(_parse_json_list(row.get("authors_json")))),
                _excel_safe("; ".join(_parse_json_list(row.get("authors_pdf_json")))),
                _excel_safe("; ".join(_parse_json_list(row.get("authors_ai_json")))),
                _excel_safe(row.get("year")),
                _excel_safe(row.get("year_pdf")),
                _excel_safe(row.get("year_ai")),
                _excel_safe(row.get("document_type")),
                _excel_safe(row.get("document_type_pdf")),
                _excel_safe(row.get("document_type_ai")),
                _excel_safe(row.get("page_count")),
                _excel_safe(row.get("md5")),
                _excel_safe(relevance.get("relevance_score")),
                _excel_safe(relevance.get("responsive")),
                _excel_safe(relevant_things_text),
                _excel_safe(relevance.get("reasoning_notes") or row.get("reasoning_notes")),
            ]
        )
    workbook.save(report_dir / "report.xlsx")
