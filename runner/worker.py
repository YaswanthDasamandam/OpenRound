"""Background verification queue worker for OpenRound."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from runner.verifier import VerificationResult, verify_archive


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def resolve_paths(
    storage_dir: str | Path | None = None,
    db_path: str | Path | None = None,
) -> tuple[Path, Path]:
    """Resolve storage_dir and db_path matching server/db.py defaults."""
    repo_root = Path(__file__).resolve().parent.parent
    resolved_storage = Path(
        storage_dir
        if storage_dir is not None
        else (os.environ.get("OPENROUND_STORAGE_DIR") or (repo_root / ".openround_s3"))
    )
    resolved_db = Path(
        db_path
        if db_path is not None
        else (os.environ.get("OPENROUND_DB_PATH") or (resolved_storage / "openround.db"))
    )
    return resolved_storage, resolved_db


def _resolve_api_url(api_url: str | None = None) -> str:
    raw = api_url or os.environ.get("OPENROUND_API_URL") or "http://127.0.0.1:8787"
    return raw.rstrip("/")


def get_connection(db_path: str | Path) -> sqlite3.Connection:
    """Open SQLite connection configured with WAL mode and 5s busy timeout."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create core OpenRound lifecycle tables if they do not yet exist."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS assessments (
            assessment_id TEXT PRIMARY KEY,
            org_id TEXT,
            created_by TEXT,
            title TEXT,
            current_revision INTEGER DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'draft',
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
            failed_gate TEXT,
            error_code TEXT,
            errors_json TEXT,
            checks_json TEXT,
            logs_tail TEXT,
            preview_url TEXT,
            started_at TEXT,
            finished_at TEXT
        );
        """
    )


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {row["name"] for row in rows}


def _update_completion(
    conn: sqlite3.Connection,
    *,
    verification_id: str,
    assessment_id: str,
    revision: int,
    result: VerificationResult,
    api_url: str,
) -> bool:
    """Persist verification result unless superseded while running. Returns True if applied."""
    finished_at = _utc_now_iso()
    status = result["status"]
    preview_url = f"{api_url}/assessments/{assessment_id}/preview" if status == "verified" else None

    conn.execute("BEGIN IMMEDIATE")
    try:
        ver_row = conn.execute(
            "SELECT status FROM assessment_verifications WHERE verification_id = ?",
            (verification_id,),
        ).fetchone()
        if ver_row is None or ver_row["status"] == "superseded" or ver_row["status"] != "verifying":
            conn.execute("ROLLBACK")
            return False

        asmt_row = conn.execute(
            "SELECT current_revision, status FROM assessments WHERE assessment_id = ?",
            (assessment_id,),
        ).fetchone()
        if asmt_row is not None:
            current_rev = asmt_row["current_revision"]
            if current_rev is not None and current_rev > revision:
                conn.execute("ROLLBACK")
                return False

        ver_cols = _table_columns(conn, "assessment_verifications")
        assignments: list[str] = [
            "status = ?",
            "failed_gate = ?",
            "error_code = ?",
            "preview_url = ?",
            "finished_at = ?",
        ]
        params: list[Any] = [
            status,
            result.get("failed_gate"),
            result.get("error_code"),
            preview_url,
            finished_at,
        ]

        if "checks_json" in ver_cols:
            assignments.append("checks_json = ?")
            params.append(json.dumps(result.get("checks") or {}))
        elif "checks" in ver_cols:
            assignments.append("checks = ?")
            params.append(json.dumps(result.get("checks") or {}))

        if "errors_json" in ver_cols:
            assignments.append("errors_json = ?")
            params.append(json.dumps(result.get("errors") or []))
        elif "errors" in ver_cols:
            assignments.append("errors = ?")
            params.append(json.dumps(result.get("errors") or []))

        if "logs_tail" in ver_cols:
            assignments.append("logs_tail = ?")
            params.append(result.get("logs_tail"))

        if "result_json" in ver_cols:
            assignments.append("result_json = ?")
            params.append(json.dumps(result))

        params.append(verification_id)
        conn.execute(
            f"UPDATE assessment_verifications SET {', '.join(assignments)} "
            "WHERE verification_id = ? AND status = 'verifying'",
            params,
        )

        if asmt_row is not None and asmt_row["status"] != "locked_published":
            title = result.get("title")
            if title:
                conn.execute(
                    "UPDATE assessments SET status = ?, title = ?, updated_at = ? "
                    "WHERE assessment_id = ? AND status != 'locked_published'",
                    (status, title, finished_at, assessment_id),
                )
            else:
                conn.execute(
                    "UPDATE assessments SET status = ?, updated_at = ? "
                    "WHERE assessment_id = ? AND status != 'locked_published'",
                    (status, finished_at, assessment_id),
                )

        conn.execute("COMMIT")
        return True
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def process_next_job(
    storage_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    api_url: str | None = None,
) -> str | None:
    """Atomically claim and process the oldest queued verification job, if any."""
    resolved_storage, resolved_db = resolve_paths(storage_dir=storage_dir, db_path=db_path)
    resolved_api_url = _resolve_api_url(api_url)

    conn = get_connection(resolved_db)
    try:
        ensure_schema(conn)

        conn.execute("BEGIN IMMEDIATE")
        try:
            job = conn.execute(
                "SELECT verification_id, assessment_id, upload_id, revision "
                "FROM assessment_verifications "
                "WHERE status = 'queued' "
                "ORDER BY rowid ASC LIMIT 1"
            ).fetchone()
            if job is None:
                conn.execute("ROLLBACK")
                return None

            verification_id: str = job["verification_id"]
            assessment_id: str = job["assessment_id"]
            upload_id: str = job["upload_id"]
            revision: int = int(job["revision"])
            started_at = _utc_now_iso()

            cur = conn.execute(
                "UPDATE assessment_verifications "
                "SET status = 'verifying', started_at = ? "
                "WHERE verification_id = ? AND status = 'queued'",
                (started_at, verification_id),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                return None
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

        upload = conn.execute(
            "SELECT upload_id, assessment_id, revision, s3_archive_uri, sha256, status "
            "FROM assessment_uploads WHERE upload_id = ?",
            (upload_id,),
        ).fetchone()
    finally:
        conn.close()

    if upload is None:
        result: VerificationResult = {
            "status": "failed",
            "title": None,
            "checks": {
                "hygiene_gate_passed": False,
                "manifest_gate_passed": False,
                "docker_build_passed": False,
                "setup_passed": False,
                "test_execution_valid": False,
                "expected_starter_outcome": None,
                "actual_starter_outcome": None,
                "tests_summary": None,
                "locked_test_files": [],
                "stripped_evaluator_files": [],
            },
            "failed_gate": "HYGIENE_GATE",
            "error_code": "UPLOAD_NOT_FOUND",
            "errors": [f"Upload '{upload_id}' not found in assessment_uploads"],
            "logs_tail": None,
        }
    else:
        try:
            result = verify_archive(
                s3_archive_uri=upload["s3_archive_uri"],
                storage_dir=resolved_storage,
                assessment_id=assessment_id,
                revision=revision,
            )
        except Exception as exc:
            result = {
                "status": "failed",
                "title": None,
                "checks": {
                    "hygiene_gate_passed": False,
                    "manifest_gate_passed": False,
                    "docker_build_passed": False,
                    "setup_passed": False,
                    "test_execution_valid": False,
                    "expected_starter_outcome": None,
                    "actual_starter_outcome": None,
                    "tests_summary": None,
                    "locked_test_files": [],
                    "stripped_evaluator_files": [],
                },
                "failed_gate": "SETUP_OR_DOCKER_GATE",
                "error_code": "RUNNER_INTERNAL_ERROR",
                "errors": [f"Runner raised unexpected error: {exc}"],
                "logs_tail": None,
            }

    conn = get_connection(resolved_db)
    try:
        _update_completion(
            conn,
            verification_id=verification_id,
            assessment_id=assessment_id,
            revision=revision,
            result=result,
            api_url=resolved_api_url,
        )
    finally:
        conn.close()

    return verification_id


def run_forever(
    poll_interval: float = 0.5,
    stop_event: threading.Event | None = None,
    storage_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    api_url: str | None = None,
) -> None:
    """Poll the SQLite verification queue until stop_event is set."""
    wait_event = stop_event or threading.Event()
    while not wait_event.is_set():
        try:
            job_id = process_next_job(
                storage_dir=storage_dir,
                db_path=db_path,
                api_url=api_url,
            )
        except Exception as exc:
            print(f"[openround-worker] error processing job: {exc}", file=sys.stderr)
            job_id = None

        if job_id is None:
            wait_event.wait(poll_interval)


if __name__ == "__main__":
    run_forever()
