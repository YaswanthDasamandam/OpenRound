"""Background verification queue worker for OpenRound."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "runner"

from openround_core.store import (
    get_conn,
    get_db_path,
    get_storage_dir,
    init_db,
    utc_now_iso,
)
from runner.verifier import VerificationResult, verify_archive

DEFAULT_LEASE_SEC = 300
_WORKER_ID = f"wrk_{uuid.uuid4().hex[:8]}"


def _lease_expires_iso(seconds: int = DEFAULT_LEASE_SEC) -> str:
    return (
        (datetime.now(timezone.utc) + timedelta(seconds=seconds))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def resolve_paths(
    storage_dir: str | Path | None = None,
    db_path: str | Path | None = None,
) -> tuple[Path, Path]:
    """Resolve storage_dir and db_path using the shared store defaults."""
    resolved_storage = get_storage_dir(storage_dir)
    resolved_db = get_db_path(db_path=db_path, storage_dir=resolved_storage)
    return resolved_storage, resolved_db


def _resolve_api_url(api_url: str | None = None) -> str:
    raw = api_url or os.environ.get("OPENROUND_API_URL") or "http://127.0.0.1:8787"
    return raw.rstrip("/")


def get_connection(db_path: str | Path) -> sqlite3.Connection:
    """Open SQLite connection configured with WAL mode and 5s busy timeout."""
    return get_conn(db_path=db_path, autocommit_transactions=True)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Ensure canonical schema exists (delegated to openround_core.store)."""
    row = conn.execute("PRAGMA database_list").fetchone()
    db_file = row["file"] if row and row["file"] else None
    init_db(db_path=db_file)


def _update_current_gate(db_path: Path, verification_id: str, gate_name: str) -> None:
    """Update current_gate and renew worker lease while verification progresses."""
    conn = get_connection(db_path)
    try:
        conn.execute(
            "UPDATE assessment_verifications SET current_gate = ?, lease_expires_at = ? "
            "WHERE verification_id = ? AND status = 'verifying'",
            (gate_name, _lease_expires_iso(), verification_id),
        )
    finally:
        conn.close()


def _is_job_cancelled(db_path: Path, verification_id: str) -> bool:
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM assessment_verifications WHERE verification_id = ?",
            (verification_id,),
        ).fetchone()
        return row is None or row["status"] != "verifying"
    finally:
        conn.close()


def _reap_expired_leases(conn: sqlite3.Connection, now_iso: str) -> None:
    """Fail orphaned verifying jobs whose worker lease expired."""
    expired = conn.execute(
        "SELECT verification_id, assessment_id, revision FROM assessment_verifications "
        "WHERE status = 'verifying' AND lease_expires_at IS NOT NULL AND lease_expires_at < ?",
        (now_iso,),
    ).fetchall()
    for row in expired:
        conn.execute(
            "UPDATE assessment_verifications "
            "SET status = 'failed', error_code = 'WORKER_LEASE_EXPIRED', "
            "errors_json = ?, finished_at = ? WHERE verification_id = ? AND status = 'verifying'",
            (json.dumps(["Verification worker lease expired"]), now_iso, row["verification_id"]),
        )
        conn.execute(
            "UPDATE assessments SET status = 'failed', updated_at = ? "
            "WHERE assessment_id = ? AND current_revision = ? AND status = 'verifying'",
            (now_iso, row["assessment_id"], row["revision"]),
        )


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
    finished_at = utc_now_iso()
    status = result["status"]
    preview_url = f"{api_url}/assessments/{assessment_id}/preview" if status == "verified" else None

    conn.execute("BEGIN IMMEDIATE")
    try:
        ver_row = conn.execute(
            "SELECT status FROM assessment_verifications WHERE verification_id = ?",
            (verification_id,),
        ).fetchone()
        if ver_row is None or ver_row["status"] != "verifying":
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

        conn.execute(
            "UPDATE assessment_verifications "
            "SET status = ?, current_gate = ?, failed_gate = ?, error_code = ?, "
            "checks_json = ?, errors_json = ?, logs_tail = ?, preview_url = ?, finished_at = ? "
            "WHERE verification_id = ? AND status = 'verifying'",
            (
                status,
                result.get("failed_gate") or "DONE",
                result.get("failed_gate"),
                result.get("error_code"),
                json.dumps(result.get("checks") or {}),
                json.dumps(result.get("errors") or []),
                result.get("logs_tail"),
                preview_url,
                finished_at,
                verification_id,
            ),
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
    init_db(db_path=resolved_db, storage_dir=resolved_storage)

    conn = get_connection(resolved_db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _reap_expired_leases(conn, utc_now_iso())
            job = conn.execute(
                "SELECT verification_id, assessment_id, upload_id, revision "
                "FROM assessment_verifications "
                "WHERE status = 'queued' "
                "ORDER BY rowid ASC LIMIT 1"
            ).fetchone()
            if job is None:
                conn.execute("COMMIT")
                return None

            verification_id: str = job["verification_id"]
            assessment_id: str = job["assessment_id"]
            upload_id: str = job["upload_id"]
            revision: int = int(job["revision"])
            started_at = utc_now_iso()

            cur = conn.execute(
                "UPDATE assessment_verifications "
                "SET status = 'verifying', current_gate = 'HYGIENE_GATE', started_at = ?, "
                "worker_id = ?, lease_expires_at = ? "
                "WHERE verification_id = ? AND status = 'queued'",
                (started_at, _WORKER_ID, _lease_expires_iso(), verification_id),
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
                "reference_solution_checked": False,
                "reference_solution_passed": None,
                "reference_tests_summary": None,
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
                on_gate=lambda gate: _update_current_gate(resolved_db, verification_id, gate),
                is_cancelled=lambda: _is_job_cancelled(resolved_db, verification_id),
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
                    "reference_solution_checked": False,
                    "reference_solution_passed": None,
                    "reference_tests_summary": None,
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
