import json
import sqlite3
import statistics
import threading
from pathlib import Path
from typing import Any

from .constants import SQLITE_JOURNAL_MODE, SQLITE_SYNCHRONOUS, SQLITE_TIMEOUT_SECONDS
from .models import ArticleRecord


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._local = threading.local()

    def connection(self) -> sqlite3.Connection:
        connection = getattr(self._local, "connection", None)
        if connection is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, timeout=SQLITE_TIMEOUT_SECONDS, check_same_thread=False)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(f"PRAGMA journal_mode = {SQLITE_JOURNAL_MODE}")
            connection.execute(f"PRAGMA synchronous = {SQLITE_SYNCHRONOUS}")
            self._local.connection = connection
        return connection

    def close(self) -> None:
        connection = getattr(self._local, "connection", None)
        if connection is not None:
            connection.close()
            self._local.connection = None

    def _table_columns(self, table_name: str) -> set[str]:
        rows = self.connection().execute(f"PRAGMA table_info({table_name})").fetchall()
        return {str(row["name"]) for row in rows}

    def _ensure_column(self, table_name: str, column_name: str, column_sql: str) -> None:
        if column_name in self._table_columns(table_name):
            return
        self.connection().execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}")

    def init_schema(self) -> None:
        conn = self.connection()
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS reference_records (
                record_hash TEXT PRIMARY KEY,
                source_message_index INTEGER NOT NULL,
                bibliographic_block TEXT NOT NULL,
                raw_context TEXT NOT NULL,
                title TEXT,
                year INTEGER,
                likely_search_terms_json TEXT NOT NULL,
                authors_json TEXT NOT NULL,
                first_author_last_name TEXT,
                source_url TEXT,
                source_url_kind TEXT,
                search_query TEXT,
                resolution_state TEXT NOT NULL DEFAULT 'unresolved',
                last_failure_type TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS documents (
                sha256 TEXT PRIMARY KEY,
                md5 TEXT,
                file_size_bytes INTEGER NOT NULL,
                storage_path TEXT NOT NULL,
                page_count INTEGER,
                discovered_at TEXT NOT NULL,
                first_source_url TEXT,
                content_type TEXT,
                original_filename TEXT,
                ingest_source TEXT,
                gemini_file_name TEXT,
                gemini_file_uri TEXT,
                gemini_file_validated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS reference_record_documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_hash TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                discovered_via TEXT NOT NULL,
                source_url TEXT,
                resolved_url TEXT NOT NULL DEFAULT '',
                search_rank INTEGER,
                notes TEXT,
                created_at TEXT NOT NULL,
                UNIQUE(record_hash, sha256, discovered_via, resolved_url),
                FOREIGN KEY(record_hash) REFERENCES reference_records(record_hash) ON DELETE CASCADE,
                FOREIGN KEY(sha256) REFERENCES documents(sha256) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS download_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_hash TEXT,
                attempted_url TEXT,
                stage TEXT NOT NULL,
                status TEXT NOT NULL,
                failure_type TEXT,
                http_status INTEGER,
                content_type TEXT,
                notes TEXT,
                debug_json TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(record_hash) REFERENCES reference_records(record_hash) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS url_fetch_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_hash TEXT,
                url TEXT NOT NULL,
                fetch_method TEXT NOT NULL,
                stage TEXT NOT NULL,
                result TEXT NOT NULL,
                http_status INTEGER,
                content_type TEXT,
                resolved_url TEXT,
                duration_ms REAL,
                thread_label TEXT,
                notes TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(record_hash) REFERENCES reference_records(record_hash) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS document_pdf_metadata (
                sha256 TEXT PRIMARY KEY,
                title_pdf TEXT,
                authors_pdf_json TEXT NOT NULL DEFAULT '[]',
                year_pdf INTEGER,
                document_type_pdf TEXT,
                subject_pdf TEXT,
                creator_pdf TEXT,
                producer_pdf TEXT,
                metadata_raw_json TEXT,
                metadata_quality TEXT,
                extracted_first_pages_text TEXT,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(sha256) REFERENCES documents(sha256) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS document_ai_metadata (
                sha256 TEXT PRIMARY KEY,
                model_name TEXT,
                title_ai TEXT,
                authors_ai_json TEXT NOT NULL DEFAULT '[]',
                year_ai INTEGER,
                document_type_ai TEXT,
                organization_ai TEXT,
                organization_acronym_ai TEXT,
                author_token_ai TEXT,
                confidence REAL,
                reasoning_notes TEXT,
                prompt_context_json TEXT,
                raw_response_json TEXT,
                relevance_json TEXT,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(sha256) REFERENCES documents(sha256) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS document_final_metadata (
                sha256 TEXT PRIMARY KEY,
                title TEXT,
                authors_json TEXT NOT NULL DEFAULT '[]',
                year INTEGER,
                document_type TEXT,
                author_display TEXT,
                author_filename_token TEXT,
                organization_name TEXT,
                organization_acronym TEXT,
                selection_reason TEXT,
                confidence REAL,
                reasoning_notes TEXT,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(sha256) REFERENCES documents(sha256) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS ai_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sha256 TEXT,
                model_name TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                candidate_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                input_cost_usd REAL NOT NULL DEFAULT 0,
                output_cost_usd REAL NOT NULL DEFAULT 0,
                total_cost_usd REAL NOT NULL DEFAULT 0,
                pricing_snapshot_json TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(sha256) REFERENCES documents(sha256) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS gemini_call_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sha256 TEXT,
                record_hash TEXT,
                call_type TEXT NOT NULL,
                model_name TEXT NOT NULL,
                attempt_number INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL,
                error_text TEXT,
                prompt_json TEXT,
                response_json TEXT,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                candidate_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                input_cost_usd REAL NOT NULL DEFAULT 0,
                output_cost_usd REAL NOT NULL DEFAULT 0,
                total_cost_usd REAL NOT NULL DEFAULT 0,
                pricing_snapshot_json TEXT,
                duration_ms REAL,
                thread_label TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(sha256) REFERENCES documents(sha256) ON DELETE SET NULL,
                FOREIGN KEY(record_hash) REFERENCES reference_records(record_hash) ON DELETE SET NULL
            );

            CREATE INDEX IF NOT EXISTS idx_reference_records_state
                ON reference_records(resolution_state);
            CREATE INDEX IF NOT EXISTS idx_download_attempts_record
                ON download_attempts(record_hash, created_at);
            CREATE INDEX IF NOT EXISTS idx_url_fetch_log_url
                ON url_fetch_log(url, created_at);
            CREATE INDEX IF NOT EXISTS idx_url_fetch_log_record
                ON url_fetch_log(record_hash, created_at);
            CREATE INDEX IF NOT EXISTS idx_gemini_call_log_sha256
                ON gemini_call_log(sha256, created_at);
            CREATE INDEX IF NOT EXISTS idx_gemini_call_log_record
                ON gemini_call_log(record_hash, created_at);
            CREATE INDEX IF NOT EXISTS idx_rrd_record_hash
                ON reference_record_documents(record_hash);
            CREATE INDEX IF NOT EXISTS idx_rrd_sha256
                ON reference_record_documents(sha256);
            """
        )
        self._ensure_column("documents", "gemini_file_name", "TEXT")
        self._ensure_column("documents", "gemini_file_uri", "TEXT")
        self._ensure_column("documents", "gemini_file_validated_at", "TEXT")
        self._ensure_column("document_ai_metadata", "relevance_json", "TEXT")
        self._ensure_column("url_fetch_log", "duration_ms", "REAL")
        self._ensure_column("url_fetch_log", "thread_label", "TEXT")
        self._ensure_column("gemini_call_log", "duration_ms", "REAL")
        self._ensure_column("gemini_call_log", "thread_label", "TEXT")
        conn.commit()

    def upsert_reference_record(self, record: ArticleRecord, now_iso: str) -> None:
        conn = self.connection()
        conn.execute(
            """
            INSERT INTO reference_records (
                record_hash,
                source_message_index,
                bibliographic_block,
                raw_context,
                title,
                year,
                likely_search_terms_json,
                authors_json,
                first_author_last_name,
                source_url,
                source_url_kind,
                search_query,
                resolution_state,
                last_failure_type,
                created_at,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unresolved', NULL, ?, ?)
            ON CONFLICT(record_hash) DO UPDATE SET
                source_message_index = excluded.source_message_index,
                bibliographic_block = excluded.bibliographic_block,
                raw_context = excluded.raw_context,
                title = excluded.title,
                year = excluded.year,
                likely_search_terms_json = excluded.likely_search_terms_json,
                authors_json = excluded.authors_json,
                first_author_last_name = excluded.first_author_last_name,
                source_url = excluded.source_url,
                source_url_kind = excluded.source_url_kind,
                search_query = excluded.search_query,
                updated_at = excluded.updated_at
            """,
            (
                record.record_hash,
                record.source_message_index,
                record.bibliographic_block,
                record.raw_context,
                record.title,
                record.year,
                json.dumps(record.likely_search_terms),
                json.dumps(record.authors),
                record.first_author_last_name,
                record.source_url,
                record.source_url_kind,
                record.search_query,
                now_iso,
                now_iso,
            ),
        )
        conn.commit()

    def fetch_reference_record(self, record_hash: str) -> sqlite3.Row | None:
        return self.connection().execute(
            "SELECT * FROM reference_records WHERE record_hash = ?",
            (record_hash,),
        ).fetchone()

    def get_unresolved_reference_records(self, limit: int | None = None) -> list[sqlite3.Row]:
        sql = """
            SELECT rr.*
            FROM reference_records rr
            WHERE NOT EXISTS (
                SELECT 1
                FROM reference_record_documents rrd
                JOIN documents d ON d.sha256 = rrd.sha256
                WHERE rrd.record_hash = rr.record_hash
            )
            ORDER BY COALESCE(rr.year, 9999), COALESCE(rr.title, ''), rr.record_hash
        """
        params: tuple[Any, ...] = ()
        if limit is not None:
            sql += " LIMIT ?"
            params = (limit,)
        return list(self.connection().execute(sql, params).fetchall())

    def delete_document(self, sha256: str) -> None:
        self.connection().execute("DELETE FROM documents WHERE sha256 = ?", (sha256,))
        self.connection().commit()

    def refresh_reference_resolution_states(self, now_iso: str) -> None:
        self.connection().execute(
            """
            UPDATE reference_records
            SET resolution_state = CASE
                WHEN EXISTS (
                    SELECT 1
                    FROM reference_record_documents rrd
                    JOIN documents d ON d.sha256 = rrd.sha256
                    WHERE rrd.record_hash = reference_records.record_hash
                ) THEN 'resolved'
                ELSE 'unresolved'
            END,
            updated_at = ?
            """,
            (now_iso,),
        )
        self.connection().commit()

    def all_documents(self) -> list[sqlite3.Row]:
        return list(self.connection().execute("SELECT * FROM documents ORDER BY discovered_at, sha256").fetchall())

    def insert_download_attempt(
        self,
        *,
        record_hash: str | None,
        attempted_url: str | None,
        stage: str,
        status: str,
        failure_type: str | None,
        http_status: int | None,
        content_type: str | None,
        notes: str | None,
        debug_payload: dict[str, Any] | None,
        now_iso: str,
    ) -> None:
        self.connection().execute(
            """
            INSERT INTO download_attempts (
                record_hash,
                attempted_url,
                stage,
                status,
                failure_type,
                http_status,
                content_type,
                notes,
                debug_json,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_hash,
                attempted_url,
                stage,
                status,
                failure_type,
                http_status,
                content_type,
                notes,
                json.dumps(debug_payload, sort_keys=True) if debug_payload is not None else None,
                now_iso,
            ),
        )
        self.connection().commit()

    def insert_url_fetch_log(
        self,
        *,
        record_hash: str | None,
        url: str,
        fetch_method: str,
        stage: str,
        result: str,
        http_status: int | None,
        content_type: str | None,
        resolved_url: str | None,
        duration_ms: float | None,
        thread_label: str | None,
        notes: str | None,
        now_iso: str,
    ) -> None:
        self.connection().execute(
            """
            INSERT INTO url_fetch_log (
                record_hash,
                url,
                fetch_method,
                stage,
                result,
                http_status,
                content_type,
                resolved_url,
                duration_ms,
                thread_label,
                notes,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_hash,
                url,
                fetch_method,
                stage,
                result,
                http_status,
                content_type,
                resolved_url,
                duration_ms,
                thread_label,
                notes,
                now_iso,
            ),
        )
        self.connection().commit()

    def upsert_document(
        self,
        *,
        sha256: str,
        md5: str,
        file_size_bytes: int,
        storage_path: str,
        page_count: int | None,
        discovered_at: str,
        first_source_url: str | None,
        content_type: str | None,
        original_filename: str | None,
        ingest_source: str | None,
    ) -> None:
        self.connection().execute(
            """
            INSERT INTO documents (
                sha256,
                md5,
                file_size_bytes,
                storage_path,
                page_count,
                discovered_at,
                first_source_url,
                content_type,
                original_filename,
                ingest_source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sha256) DO UPDATE SET
                md5 = excluded.md5,
                file_size_bytes = excluded.file_size_bytes,
                storage_path = excluded.storage_path,
                page_count = COALESCE(documents.page_count, excluded.page_count),
                first_source_url = COALESCE(documents.first_source_url, excluded.first_source_url),
                content_type = COALESCE(documents.content_type, excluded.content_type),
                original_filename = COALESCE(documents.original_filename, excluded.original_filename),
                ingest_source = COALESCE(documents.ingest_source, excluded.ingest_source)
            """,
            (
                sha256,
                md5,
                file_size_bytes,
                storage_path,
                page_count,
                discovered_at,
                first_source_url,
                content_type,
                original_filename,
                ingest_source,
            ),
        )
        self.connection().commit()

    def fetch_document(self, sha256: str) -> sqlite3.Row | None:
        return self.connection().execute(
            "SELECT * FROM documents WHERE sha256 = ?",
            (sha256,),
        ).fetchone()

    def set_document_gemini_file(
        self,
        sha256: str,
        *,
        gemini_file_name: str | None,
        gemini_file_uri: str | None,
        validated_at: str | None,
    ) -> None:
        self.connection().execute(
            """
            UPDATE documents
            SET gemini_file_name = ?,
                gemini_file_uri = ?,
                gemini_file_validated_at = ?
            WHERE sha256 = ?
            """,
            (gemini_file_name, gemini_file_uri, validated_at, sha256),
        )
        self.connection().commit()

    def link_reference_to_document(
        self,
        *,
        record_hash: str,
        sha256: str,
        discovered_via: str,
        source_url: str | None,
        resolved_url: str | None,
        search_rank: int | None,
        notes: str | None,
        now_iso: str,
    ) -> None:
        resolved_key = resolved_url or ""
        self.connection().execute(
            """
            INSERT OR IGNORE INTO reference_record_documents (
                record_hash,
                sha256,
                discovered_via,
                source_url,
                resolved_url,
                search_rank,
                notes,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_hash,
                sha256,
                discovered_via,
                source_url,
                resolved_key,
                search_rank,
                notes,
                now_iso,
            ),
        )
        self.connection().execute(
            """
            UPDATE reference_records
            SET resolution_state = 'resolved',
                last_failure_type = NULL,
                updated_at = ?
            WHERE record_hash = ?
            """,
            (now_iso, record_hash),
        )
        self.connection().commit()

    def mark_reference_failure(self, record_hash: str, failure_type: str, now_iso: str) -> None:
        self.connection().execute(
            """
            UPDATE reference_records
            SET last_failure_type = ?,
                resolution_state = CASE
                    WHEN resolution_state = 'resolved' THEN resolution_state
                    ELSE 'unresolved'
                END,
                updated_at = ?
            WHERE record_hash = ?
            """,
            (failure_type, now_iso, record_hash),
        )
        self.connection().commit()

    def upsert_pdf_metadata(self, sha256: str, payload: dict[str, Any], now_iso: str) -> None:
        self.connection().execute(
            """
            INSERT INTO document_pdf_metadata (
                sha256,
                title_pdf,
                authors_pdf_json,
                year_pdf,
                document_type_pdf,
                subject_pdf,
                creator_pdf,
                producer_pdf,
                metadata_raw_json,
                metadata_quality,
                extracted_first_pages_text,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sha256) DO UPDATE SET
                title_pdf = excluded.title_pdf,
                authors_pdf_json = excluded.authors_pdf_json,
                year_pdf = excluded.year_pdf,
                document_type_pdf = excluded.document_type_pdf,
                subject_pdf = excluded.subject_pdf,
                creator_pdf = excluded.creator_pdf,
                producer_pdf = excluded.producer_pdf,
                metadata_raw_json = excluded.metadata_raw_json,
                metadata_quality = excluded.metadata_quality,
                extracted_first_pages_text = excluded.extracted_first_pages_text,
                updated_at = excluded.updated_at
            """,
            (
                sha256,
                payload.get("title_pdf"),
                json.dumps(payload.get("authors_pdf", [])),
                payload.get("year_pdf"),
                payload.get("document_type_pdf"),
                payload.get("subject_pdf"),
                payload.get("creator_pdf"),
                payload.get("producer_pdf"),
                json.dumps(payload.get("metadata_raw", {}), sort_keys=True),
                payload.get("metadata_quality"),
                payload.get("extracted_first_pages_text"),
                now_iso,
            ),
        )
        self.connection().commit()

    def upsert_ai_metadata(self, sha256: str, payload: dict[str, Any], now_iso: str) -> None:
        self.connection().execute(
            """
            INSERT INTO document_ai_metadata (
                sha256,
                model_name,
                title_ai,
                authors_ai_json,
                year_ai,
                document_type_ai,
                organization_ai,
                organization_acronym_ai,
                author_token_ai,
                confidence,
                reasoning_notes,
                prompt_context_json,
                raw_response_json,
                relevance_json,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sha256) DO UPDATE SET
                model_name = COALESCE(excluded.model_name, document_ai_metadata.model_name),
                title_ai = COALESCE(excluded.title_ai, document_ai_metadata.title_ai),
                authors_ai_json = COALESCE(excluded.authors_ai_json, document_ai_metadata.authors_ai_json),
                year_ai = COALESCE(excluded.year_ai, document_ai_metadata.year_ai),
                document_type_ai = COALESCE(excluded.document_type_ai, document_ai_metadata.document_type_ai),
                organization_ai = COALESCE(excluded.organization_ai, document_ai_metadata.organization_ai),
                organization_acronym_ai = COALESCE(excluded.organization_acronym_ai, document_ai_metadata.organization_acronym_ai),
                author_token_ai = COALESCE(excluded.author_token_ai, document_ai_metadata.author_token_ai),
                confidence = COALESCE(excluded.confidence, document_ai_metadata.confidence),
                reasoning_notes = COALESCE(excluded.reasoning_notes, document_ai_metadata.reasoning_notes),
                prompt_context_json = COALESCE(excluded.prompt_context_json, document_ai_metadata.prompt_context_json),
                raw_response_json = COALESCE(excluded.raw_response_json, document_ai_metadata.raw_response_json),
                relevance_json = COALESCE(excluded.relevance_json, document_ai_metadata.relevance_json),
                updated_at = excluded.updated_at
            """,
            (
                sha256,
                payload.get("model_name"),
                payload.get("title_ai"),
                json.dumps(payload["authors_ai"]) if "authors_ai" in payload else None,
                payload.get("year_ai"),
                payload.get("document_type_ai"),
                payload.get("organization_ai"),
                payload.get("organization_acronym_ai"),
                payload.get("author_token_ai"),
                payload.get("confidence"),
                payload.get("reasoning_notes"),
                json.dumps(payload.get("prompt_context", {}), sort_keys=True)
                if payload.get("prompt_context") is not None
                else None,
                json.dumps(payload.get("raw_response", {}), sort_keys=True)
                if payload.get("raw_response") is not None
                else None,
                json.dumps(payload.get("relevance", {}), sort_keys=True)
                if payload.get("relevance") is not None
                else None,
                now_iso,
            ),
        )
        self.connection().commit()

    def upsert_final_metadata(self, sha256: str, payload: dict[str, Any], now_iso: str) -> None:
        self.connection().execute(
            """
            INSERT INTO document_final_metadata (
                sha256,
                title,
                authors_json,
                year,
                document_type,
                author_display,
                author_filename_token,
                organization_name,
                organization_acronym,
                selection_reason,
                confidence,
                reasoning_notes,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sha256) DO UPDATE SET
                title = excluded.title,
                authors_json = excluded.authors_json,
                year = excluded.year,
                document_type = excluded.document_type,
                author_display = excluded.author_display,
                author_filename_token = excluded.author_filename_token,
                organization_name = excluded.organization_name,
                organization_acronym = excluded.organization_acronym,
                selection_reason = excluded.selection_reason,
                confidence = excluded.confidence,
                reasoning_notes = excluded.reasoning_notes,
                updated_at = excluded.updated_at
            """,
            (
                sha256,
                payload.get("title"),
                json.dumps(payload.get("authors", [])),
                payload.get("year"),
                payload.get("document_type"),
                payload.get("author_display"),
                payload.get("author_filename_token"),
                payload.get("organization_name"),
                payload.get("organization_acronym"),
                payload.get("selection_reason"),
                payload.get("confidence"),
                payload.get("reasoning_notes"),
                now_iso,
            ),
        )
        self.connection().commit()

    def upsert_document_relevance(self, sha256: str, *, model_name: str | None, relevance: dict[str, Any], now_iso: str) -> None:
        self.connection().execute(
            """
            INSERT INTO document_ai_metadata (
                sha256,
                model_name,
                authors_ai_json,
                relevance_json,
                updated_at
            ) VALUES (?, ?, '[]', ?, ?)
            ON CONFLICT(sha256) DO UPDATE SET
                model_name = COALESCE(excluded.model_name, document_ai_metadata.model_name),
                relevance_json = excluded.relevance_json,
                updated_at = excluded.updated_at
            """,
            (
                sha256,
                model_name,
                json.dumps(relevance, sort_keys=True),
                now_iso,
            ),
        )
        self.connection().commit()

    def insert_ai_usage(self, sha256: str, payload: dict[str, Any], now_iso: str) -> None:
        self.connection().execute(
            """
            INSERT INTO ai_usage (
                sha256,
                model_name,
                prompt_tokens,
                candidate_tokens,
                total_tokens,
                input_cost_usd,
                output_cost_usd,
                total_cost_usd,
                pricing_snapshot_json,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sha256,
                payload.get("model_name"),
                payload.get("prompt_tokens", 0),
                payload.get("candidate_tokens", 0),
                payload.get("total_tokens", 0),
                payload.get("input_cost_usd", 0.0),
                payload.get("output_cost_usd", 0.0),
                payload.get("total_cost_usd", 0.0),
                json.dumps(payload.get("pricing_snapshot", {}), sort_keys=True),
                now_iso,
            ),
        )
        self.connection().commit()

    def insert_gemini_call_log(self, payload: dict[str, Any]) -> None:
        self.connection().execute(
            """
            INSERT INTO gemini_call_log (
                sha256,
                record_hash,
                call_type,
                model_name,
                attempt_number,
                status,
                error_text,
                prompt_json,
                response_json,
                prompt_tokens,
                candidate_tokens,
                total_tokens,
                input_cost_usd,
                output_cost_usd,
                total_cost_usd,
                pricing_snapshot_json,
                duration_ms,
                thread_label,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.get("sha256"),
                payload.get("record_hash"),
                payload["call_type"],
                payload["model_name"],
                payload.get("attempt_number", 1),
                payload["status"],
                payload.get("error_text"),
                json.dumps(payload.get("prompt_json", {}), sort_keys=True),
                json.dumps(payload.get("response_json", {}), sort_keys=True),
                payload.get("prompt_tokens", 0),
                payload.get("candidate_tokens", 0),
                payload.get("total_tokens", 0),
                payload.get("input_cost_usd", 0.0),
                payload.get("output_cost_usd", 0.0),
                payload.get("total_cost_usd", 0.0),
                json.dumps(payload.get("pricing_snapshot", {}), sort_keys=True),
                payload.get("duration_ms"),
                payload.get("thread_label"),
                payload["created_at"],
            ),
        )
        self.connection().commit()

    def document_has_processing(self, sha256: str) -> bool:
        row = self.connection().execute(
            """
            SELECT 1
            FROM document_final_metadata f
            JOIN document_ai_metadata a ON a.sha256 = f.sha256
            WHERE f.sha256 = ?
            AND a.relevance_json IS NOT NULL
            """,
            (sha256,),
        ).fetchone()
        return row is not None

    def get_processing_context(self, sha256: str) -> dict[str, Any]:
        conn = self.connection()
        document = conn.execute(
            "SELECT * FROM documents WHERE sha256 = ?",
            (sha256,),
        ).fetchone()
        pdf_metadata = conn.execute(
            "SELECT * FROM document_pdf_metadata WHERE sha256 = ?",
            (sha256,),
        ).fetchone()
        ai_metadata = conn.execute(
            "SELECT * FROM document_ai_metadata WHERE sha256 = ?",
            (sha256,),
        ).fetchone()
        final_metadata = conn.execute(
            "SELECT * FROM document_final_metadata WHERE sha256 = ?",
            (sha256,),
        ).fetchone()
        return {
            "document": dict(document) if document else None,
            "pdf_metadata": dict(pdf_metadata) if pdf_metadata else None,
            "ai_metadata": dict(ai_metadata) if ai_metadata else None,
            "final_metadata": dict(final_metadata) if final_metadata else None,
        }

    def get_reference_candidates_for_manual_match(self) -> list[sqlite3.Row]:
        return list(
            self.connection().execute(
                """
                SELECT rr.*
                FROM reference_records rr
                LEFT JOIN reference_record_documents rrd
                    ON rr.record_hash = rrd.record_hash
                WHERE rrd.id IS NULL
                ORDER BY rr.updated_at DESC, rr.record_hash
                """
            ).fetchall()
        )

    def manual_fetch_rows(self) -> list[sqlite3.Row]:
        return list(
            self.connection().execute(
                """
                WITH latest_failed_url AS (
                    SELECT ufl.*
                    FROM url_fetch_log ufl
                    WHERE ufl.result IN ('exception', 'failed', 'http_error', 'no_response')
                    AND NOT EXISTS (
                        SELECT 1
                        FROM url_fetch_log ok
                        WHERE ok.record_hash IS ufl.record_hash
                        AND ok.url = ufl.url
                        AND ok.result = 'downloaded_pdf'
                    )
                    AND ufl.id = (
                        SELECT u2.id
                        FROM url_fetch_log u2
                        WHERE u2.record_hash IS ufl.record_hash
                        AND u2.url = ufl.url
                        ORDER BY u2.created_at DESC, u2.id DESC
                        LIMIT 1
                    )
                ),
                latest_failed_attempt AS (
                    SELECT da.*
                    FROM download_attempts da
                    WHERE da.attempted_url IS NOT NULL
                    AND da.status IN ('failed', 'exception')
                    AND da.id = (
                        SELECT da2.id
                        FROM download_attempts da2
                        WHERE da2.record_hash IS da.record_hash
                        AND da2.attempted_url = da.attempted_url
                        ORDER BY da2.created_at DESC, da2.id DESC
                        LIMIT 1
                    )
                ),
                unresolved_reference AS (
                    SELECT rr.record_hash,
                           rr.title,
                           rr.search_query,
                           rr.bibliographic_block,
                           rr.last_failure_type,
                           da.attempted_url,
                           da.stage,
                           da.status,
                           da.failure_type,
                           da.notes,
                           da.created_at
                    FROM reference_records rr
                    LEFT JOIN reference_record_documents rrd
                        ON rr.record_hash = rrd.record_hash
                    LEFT JOIN download_attempts da
                        ON da.id = (
                            SELECT da2.id
                            FROM download_attempts da2
                            WHERE da2.record_hash = rr.record_hash
                            ORDER BY da2.created_at DESC, da2.id DESC
                            LIMIT 1
                        )
                    WHERE rrd.id IS NULL
                )
                SELECT * FROM unresolved_reference
                UNION
                SELECT rr.record_hash,
                       rr.title,
                       rr.search_query,
                       rr.bibliographic_block,
                       rr.last_failure_type,
                       lfu.url AS attempted_url,
                       lfu.stage,
                       lfu.result AS status,
                       NULL AS failure_type,
                       COALESCE(lfu.notes, lfu.fetch_method) AS notes,
                       lfu.created_at
                FROM latest_failed_url lfu
                LEFT JOIN reference_records rr ON rr.record_hash = lfu.record_hash
                UNION
                SELECT rr.record_hash,
                       rr.title,
                       rr.search_query,
                       rr.bibliographic_block,
                       rr.last_failure_type,
                       lfa.attempted_url,
                       lfa.stage,
                       lfa.status,
                       lfa.failure_type,
                       lfa.notes,
                       lfa.created_at
                FROM latest_failed_attempt lfa
                LEFT JOIN reference_records rr ON rr.record_hash = lfa.record_hash
                ORDER BY created_at DESC, record_hash
                """
            ).fetchall()
        )

    def report_rows(self) -> list[sqlite3.Row]:
        return list(
            self.connection().execute(
                """
                SELECT d.sha256,
                       d.md5,
                       d.storage_path,
                       d.file_size_bytes,
                       d.page_count,
                       d.first_source_url,
                       d.gemini_file_name,
                       d.gemini_file_uri,
                       d.gemini_file_validated_at,
                       f.title,
                       f.year,
                       f.document_type,
                       f.author_display,
                       f.author_filename_token,
                       f.organization_name,
                       f.organization_acronym,
                       f.selection_reason,
                       f.confidence,
                       f.reasoning_notes,
                       f.authors_json,
                       p.title_pdf,
                       p.year_pdf,
                       p.document_type_pdf,
                       p.authors_pdf_json,
                       a.title_ai,
                       a.year_ai,
                       a.document_type_ai,
                       a.authors_ai_json,
                       a.organization_ai,
                       a.organization_acronym_ai,
                       a.author_token_ai,
                       a.confidence AS ai_confidence,
                       a.reasoning_notes AS ai_reasoning_notes,
                       a.relevance_json
                FROM documents d
                LEFT JOIN document_final_metadata f ON d.sha256 = f.sha256
                LEFT JOIN document_pdf_metadata p ON d.sha256 = p.sha256
                LEFT JOIN document_ai_metadata a ON d.sha256 = a.sha256
                ORDER BY COALESCE(f.year, p.year_pdf, a.year_ai, 9999),
                         COALESCE(f.title, p.title_pdf, a.title_ai, d.sha256)
                """
            ).fetchall()
        )

    def reference_to_document_rows(self) -> list[sqlite3.Row]:
        return list(
            self.connection().execute(
                """
                SELECT rr.record_hash,
                       rr.title AS reference_title,
                       rr.search_query,
                       rr.bibliographic_block,
                       rrd.sha256,
                       rrd.discovered_via,
                       rrd.source_url,
                       rrd.resolved_url,
                       f.title,
                       f.year,
                       f.author_display
                FROM reference_record_documents rrd
                JOIN reference_records rr ON rr.record_hash = rrd.record_hash
                LEFT JOIN document_final_metadata f ON f.sha256 = rrd.sha256
                ORDER BY COALESCE(rr.year, 9999), COALESCE(rr.title, ''), rrd.id
                """
            ).fetchall()
        )

    def ai_usage_summary(self) -> sqlite3.Row:
        row = self.connection().execute(
            """
            SELECT COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                   COALESCE(SUM(candidate_tokens), 0) AS candidate_tokens,
                   COALESCE(SUM(total_tokens), 0) AS total_tokens,
                   COALESCE(SUM(input_cost_usd), 0) AS input_cost_usd,
                   COALESCE(SUM(output_cost_usd), 0) AS output_cost_usd,
                   COALESCE(SUM(total_cost_usd), 0) AS total_cost_usd
            FROM ai_usage
            """
        ).fetchone()
        if row is None:
            raise RuntimeError("Unable to summarize ai_usage")
        return row

    def gemini_call_summary(self) -> dict[str, Any]:
        row = self.connection().execute(
            """
            SELECT COUNT(*) AS call_count,
                   COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                   COALESCE(SUM(candidate_tokens), 0) AS candidate_tokens,
                   COALESCE(SUM(total_tokens), 0) AS total_tokens,
                   COALESCE(SUM(input_cost_usd), 0) AS input_cost_usd,
                   COALESCE(SUM(output_cost_usd), 0) AS output_cost_usd,
                   COALESCE(SUM(total_cost_usd), 0) AS total_cost_usd
            FROM gemini_call_log
            WHERE status = 'success'
            AND call_type NOT LIKE 'relevance_file_%'
            """
        ).fetchone()
        if row is None:
            raise RuntimeError("Unable to summarize gemini_call_log")
        durations = [
            float(item["duration_ms"])
            for item in self.connection()
            .execute(
                """
                SELECT duration_ms
                FROM gemini_call_log
                WHERE status = 'success'
                AND call_type NOT LIKE 'relevance_file_%'
                AND duration_ms IS NOT NULL
                """
            )
            .fetchall()
        ]
        summary = dict(row)
        summary["median_duration_ms"] = statistics.median(durations) if durations else None
        return summary
