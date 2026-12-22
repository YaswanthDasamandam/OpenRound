"""Shared SQLite lifecycle store and local-S3 path helpers for OpenRound."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def get_storage_dir(storage_dir: str | Path | None = None) -> Path:
    """Return root directory for local S3 storage."""
    if storage_dir is not None:
        return Path(storage_dir)
    env_val = os.environ.get("OPENROUND_STORAGE_DIR")
    if env_val:
        return Path(env_val)
    return _REPO_ROOT / ".openround_s3"


def get_db_path(
    db_path: str | Path | None = None,
    storage_dir: str | Path | None = None,
) -> Path:
    """Return path to the SQLite lifecycle database."""
    if db_path is not None:
        return Path(db_path)
    env_val = os.environ.get("OPENROUND_DB_PATH")
    if env_val:
        return Path(env_val)
    return get_storage_dir(storage_dir) / "openround.db"


def get_conn(
    db_path: str | Path | None = None,
    storage_dir: str | Path | None = None,
    *,
    autocommit_transactions: bool = False,
) -> sqlite3.Connection:
    """Open SQLite connection configured with WAL mode and 5s busy timeout."""
    resolved_db = get_db_path(db_path=db_path, storage_dir=storage_dir)
    resolved_db.parent.mkdir(parents=True, exist_ok=True)
    kwargs: dict = {"timeout": 5.0}
    if autocommit_transactions:
        kwargs["isolation_level"] = None
    conn = sqlite3.connect(str(resolved_db), **kwargs)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def init_db(
    db_path: str | Path | None = None,
    storage_dir: str | Path | None = None,
) -> None:
    """Ensure the canonical OpenRound lifecycle tables exist."""
    get_storage_dir(storage_dir).mkdir(parents=True, exist_ok=True)
    conn = get_conn(db_path=db_path, storage_dir=storage_dir)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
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
                finished_at TEXT,
                worker_id TEXT,
                lease_expires_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_uploads_asmt_rev
                ON assessment_uploads (assessment_id, revision);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_uploads_uploaded_rev
                ON assessment_uploads (assessment_id, revision)
                WHERE status = 'uploaded';
            CREATE INDEX IF NOT EXISTS idx_verifications_status_rowid
                ON assessment_verifications (status, assessment_id);
            """
        )
        existing_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(assessment_verifications)").fetchall()
        }
        if "worker_id" not in existing_cols:
            conn.execute("ALTER TABLE assessment_verifications ADD COLUMN worker_id TEXT")
        if "lease_expires_at" not in existing_cols:
            conn.execute("ALTER TABLE assessment_verifications ADD COLUMN lease_expires_at TEXT")
        conn.commit()
    finally:
        conn.close()


def resolve_s3_uri(uri: str, storage_dir: str | Path | None = None) -> Path:
    """Resolve local-s3://<rel> (or s3://<bucket>/<rel>) strictly inside storage_dir."""
    root = get_storage_dir(storage_dir).resolve()
    cleaned = uri.strip()
    if cleaned.startswith("local-s3://"):
        rel = cleaned[len("local-s3://") :].lstrip("/")
    elif cleaned.startswith("s3://"):
        without_scheme = cleaned[len("s3://") :]
        parts = without_scheme.split("/", 1)
        rel = (parts[1] if len(parts) == 2 else "").lstrip("/")
    else:
        raise ValueError(f"Unsupported storage URI scheme: {uri}")

    if not rel:
        raise ValueError(f"Empty path in storage URI: {uri}")
    candidate = (root / rel).resolve()
    if not candidate.is_relative_to(root):
        raise ValueError(f"Storage URI escapes root directory: {uri}")
    return candidate
