"""SQLite persistence and local S3 storage path helpers."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

LOCAL_S3_PREFIX = "local-s3://"


def get_storage_dir() -> Path:
    """Return the root directory for local S3 archive storage."""
    return Path(
        os.environ.get(
            "OPENROUND_STORAGE_DIR",
            Path(__file__).resolve().parent.parent / ".openround_s3",
        )
    )


def get_db_path() -> Path:
    """Return the path to the SQLite database file."""
    return Path(os.environ.get("OPENROUND_DB_PATH", get_storage_dir() / "openround.db"))


def get_conn() -> sqlite3.Connection:
    """Open a configured SQLite connection with WAL mode and busy timeout."""
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def init_db() -> None:
    """Initialize required SQLite tables if they do not exist."""
    conn = get_conn()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS assessments (
                assessment_id TEXT PRIMARY KEY,
                org_id TEXT NOT NULL,
                created_by TEXT NOT NULL,
                title TEXT,
                current_revision INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                locked_upload_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS assessment_uploads (
                upload_id TEXT PRIMARY KEY,
                assessment_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                source_type TEXT NOT NULL,
                s3_archive_uri TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                files_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                error_code TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS assessment_verifications (
                verification_id TEXT PRIMARY KEY,
                assessment_id TEXT NOT NULL,
                upload_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                status TEXT NOT NULL,
                current_gate TEXT,
                failed_gate TEXT,
                error_code TEXT,
                checks_json TEXT,
                errors_json TEXT,
                logs_tail TEXT,
                preview_url TEXT,
                started_at TEXT,
                finished_at TEXT
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def resolve_s3_uri(uri: str) -> Path:
    """Resolve a local-s3:// URI safely inside the local storage directory."""
    if not uri.startswith(LOCAL_S3_PREFIX):
        raise ValueError(f"Unsupported storage URI scheme: {uri}")
    rel = uri[len(LOCAL_S3_PREFIX) :].lstrip("/\\")
    if not rel:
        raise ValueError("Empty storage URI path")
    storage_root = get_storage_dir().resolve()
    target = (storage_root / rel).resolve()
    if not target.is_relative_to(storage_root):
        raise ValueError(f"Storage URI escapes storage root: {uri}")
    return target


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
