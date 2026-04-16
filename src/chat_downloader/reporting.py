import html
import json
import shutil
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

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


def generate_manual_fetch_html(db: Database, output_path: Path) -> None:
    rows = [dict(row) for row in db.manual_fetch_rows()]
    lines = [
        "<!doctype html>",
        "<html><head><meta charset='utf-8'><title>Manual Fetch Queue</title></head><body>",
        "<h1>Manual Fetch Queue</h1>",
        "<p>These references or source URLs still need manual attention.</p>",
        "<ul>",
    ]
    for row in rows:
        target = row.get("attempted_url") or ""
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
        if not isinstance(relevant_things, list) or not relevant_things:
            continue
        row["relevance"] = relevance
        row["relevant_things"] = relevant_things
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
    references = [dict(row) for row in db.reference_to_document_rows() if row["sha256"] in linked_files]
    html_lines = [
        "<!doctype html>",
        "<html><head><meta charset='utf-8'><title>Document Report</title>",
        "<style>",
        "body { font-family: sans-serif; margin: 1.5rem; }",
        "table { border-collapse: collapse; width: 100%; }",
        "th, td { border: 1px solid #ccc; padding: 0.4rem; text-align: left; vertical-align: top; }",
        "th { cursor: pointer; background: #f5f5f5; }",
        "th.sort-asc::after { content: ' ▲'; }",
        "th.sort-desc::after { content: ' ▼'; }",
        "#table-filter { width: 24rem; max-width: 100%; padding: 0.4rem; margin: 0.75rem 0 1rem; }",
        "code { font-size: 0.9em; }",
        "</style>",
        "</head><body>",
        "<h1>Document Report</h1>",
        "<p>"
        f"Gemini queries: {usage['call_count']} | "
        f"Prompt tokens: {usage['prompt_tokens']} | "
        f"Candidate tokens: {usage['candidate_tokens']} | "
        f"Total tokens: {usage['total_tokens']} | "
        f"{median_duration_display} | "
        f"Estimated cost: ${usage['total_cost_usd']:.4f}"
        "</p>",
        f"<h2>Documents ({len(rows)} responsive PDFs)</h2>",
        "<label for='table-filter'>Filter rows:</label>",
        "<input id='table-filter' type='search' placeholder='Type to filter the document table'>",
        "<table id='documents-table' border='1' cellspacing='0' cellpadding='6'>",
        "<thead><tr>"
        "<th>Title</th><th>Author</th><th>Year</th><th>Pages</th><th>Type</th><th>Relevance</th><th>Responsive</th><th>Relevant Things</th><th>Confidence</th><th>Reasoning</th>"
        "</tr></thead><tbody>",
    ]
    for row in rows:
        link = linked_files.get(row["sha256"])
        title = html.escape(row.get("title") or row.get("title_pdf") or row.get("title_ai") or "Untitled document")
        if link:
            title = f"<a href='{html.escape(link)}'>{title}</a>"
        relevant_things_html = "<br>".join(
            html.escape(
                f"p. {item.get('page_number')}: {item.get('summary')}"
                if item.get("page_number")
                else str(item.get("summary", ""))
            )
            for item in row.get("relevant_things", [])
            if item.get("summary")
        )
        relevance = row.get("relevance", {})
        html_lines.append(
            "<tr>"
            f"<td>{title}</td>"
            f"<td>{html.escape(_safe_display(row.get('author_display') or _parse_json_list(row.get('authors_json'))))}</td>"
            f"<td>{html.escape(_safe_display(row.get('year')))}</td>"
            f"<td>{html.escape(_safe_display(row.get('page_count')))}</td>"
            f"<td>{html.escape(_safe_display(row.get('document_type')))}</td>"
            f"<td>{html.escape(_safe_display(relevance.get('relevance_score')))}</td>"
            f"<td>{html.escape(_safe_display(relevance.get('responsive')))}</td>"
            f"<td>{relevant_things_html}</td>"
            f"<td>{html.escape(_safe_display(row.get('confidence')))}</td>"
            f"<td>{html.escape(_safe_display(relevance.get('reasoning_notes') or row.get('reasoning_notes')))}</td>"
            "</tr>"
        )
    html_lines.extend(
        [
            "</tbody></table>",
            "<script>",
            "(() => {",
            "  const table = document.getElementById('documents-table');",
            "  const tbody = table.querySelector('tbody');",
            "  const headers = Array.from(table.querySelectorAll('th'));",
            "  const filter = document.getElementById('table-filter');",
            "  let sortState = { index: -1, dir: 1 };",
            "  function textValue(row, index) { return row.children[index]?.innerText.trim() || ''; }",
            "  function normalize(value) { const n = Number(value); return Number.isFinite(n) && value !== '' ? n : value.toLowerCase(); }",
            "  headers.forEach((header, index) => {",
            "    header.addEventListener('click', () => {",
            "      const rows = Array.from(tbody.querySelectorAll('tr'));",
            "      const dir = sortState.index === index ? -sortState.dir : 1;",
            "      sortState = { index, dir };",
            "      headers.forEach(h => h.classList.remove('sort-asc', 'sort-desc'));",
            "      header.classList.add(dir === 1 ? 'sort-asc' : 'sort-desc');",
            "      rows.sort((a, b) => {",
            "        const av = normalize(textValue(a, index));",
            "        const bv = normalize(textValue(b, index));",
            "        if (av < bv) return -1 * dir;",
            "        if (av > bv) return 1 * dir;",
            "        return 0;",
            "      });",
            "      rows.forEach(row => tbody.appendChild(row));",
            "    });",
            "  });",
            "  filter.addEventListener('input', () => {",
            "    const needle = filter.value.toLowerCase();",
            "    Array.from(tbody.querySelectorAll('tr')).forEach((row) => {",
            "      row.style.display = row.innerText.toLowerCase().includes(needle) ? '' : 'none';",
            "    });",
            "  });",
            "})();",
            "</script>",
            "<h2>Reference Mapping</h2>",
            "<ul>",
        ]
    )
    for row in references:
        display_title = row.get("reference_title") or row.get("search_query") or row["record_hash"]
        target = linked_files.get(row["sha256"])
        if target:
            document_link = f"<a href='{html.escape(target)}'>{html.escape(row.get('title') or 'Linked document')}</a>"
        else:
            document_link = html.escape(row.get("title") or "Linked document")
        html_lines.append(
            "<li>"
            f"{html.escape(display_title)} -> {document_link} "
            f"({html.escape(row.get('discovered_via') or '')})"
            "</li>"
        )
    html_lines.extend(["</ul>", "</body></html>"])
    (report_dir / "report.html").write_text("\n".join(html_lines) + "\n", encoding="utf-8")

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
        "confidence",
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
                _excel_safe(row.get("confidence")),
                _excel_safe(relevance.get("reasoning_notes") or row.get("reasoning_notes")),
            ]
        )
    workbook.save(report_dir / "report.xlsx")
