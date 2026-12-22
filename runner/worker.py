"""Background verification queue worker for OpenRound."""

from __future__ import annotations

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

from openround_core.repository import SQLiteAssessmentRepository, VerificationQueueRepository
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


def _empty_failed_checks() -> dict[str, Any]:
    return {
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
    }


def process_next_job(
    storage_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    api_url: str | None = None,
    repo: VerificationQueueRepository | None = None,
) -> str | None:
    """Atomically claim and process the oldest queued verification job, if any."""
    resolved_storage, resolved_db = resolve_paths(storage_dir=storage_dir, db_path=db_path)
    resolved_api_url = _resolve_api_url(api_url)
    if repo is None:
        init_db(db_path=resolved_db, storage_dir=resolved_storage)
        repo = SQLiteAssessmentRepository(db_path=resolved_db, storage_dir=resolved_storage)

    claim = repo.claim_next_job(
        worker_id=_WORKER_ID,
        now_iso=utc_now_iso(),
        lease_expires_at=_lease_expires_iso(),
    )
    if claim is None:
        return None

    job = claim.job
    upload = claim.upload

    if upload is None:
        result: VerificationResult = {
            "status": "failed",
            "title": None,
            "checks": _empty_failed_checks(),  # type: ignore[typeddict-item]
            "failed_gate": "HYGIENE_GATE",
            "error_code": "UPLOAD_NOT_FOUND",
            "errors": [f"Upload '{job.upload_id}' not found in assessment_uploads"],
            "logs_tail": None,
        }
    else:
        heartbeat_stop = threading.Event()

        def _lease_heartbeat() -> None:
            interval = max(1.0, DEFAULT_LEASE_SEC / 3.0)
            while not heartbeat_stop.wait(interval):
                try:
                    repo.renew_lease(job.verification_id, lease_expires_at=_lease_expires_iso())
                except Exception:
                    pass

        heartbeat_thread = threading.Thread(
            target=_lease_heartbeat,
            daemon=True,
            name=f"openround-lease-{job.verification_id}",
        )
        heartbeat_thread.start()
        try:
            result = verify_archive(
                s3_archive_uri=upload.s3_archive_uri,
                storage_dir=resolved_storage,
                assessment_id=job.assessment_id,
                revision=job.revision,
                on_gate=lambda gate: repo.update_current_gate(
                    job.verification_id,
                    gate_name=gate,
                    lease_expires_at=_lease_expires_iso(),
                ),
                is_cancelled=lambda: repo.is_job_cancelled(job.verification_id),
            )
        except Exception as exc:
            result = {
                "status": "failed",
                "title": None,
                "checks": _empty_failed_checks(),  # type: ignore[typeddict-item]
                "failed_gate": "SETUP_OR_DOCKER_GATE",
                "error_code": "RUNNER_INTERNAL_ERROR",
                "errors": [f"Runner raised unexpected error: {exc}"],
                "logs_tail": None,
            }
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=1.0)

    preview_url = (
        f"{resolved_api_url}/assessments/{job.assessment_id}/preview"
        if result["status"] == "verified"
        else None
    )
    repo.complete_job(
        verification_id=job.verification_id,
        assessment_id=job.assessment_id,
        revision=job.revision,
        result=dict(result),
        preview_url=preview_url,
        finished_at=utc_now_iso(),
    )
    return job.verification_id


def run_forever(
    poll_interval: float = 0.5,
    stop_event: threading.Event | None = None,
    storage_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    api_url: str | None = None,
    repo: VerificationQueueRepository | None = None,
) -> None:
    """Poll the verification queue until stop_event is set."""
    wait_event = stop_event or threading.Event()
    while not wait_event.is_set():
        try:
            job_id = process_next_job(
                storage_dir=storage_dir,
                db_path=db_path,
                api_url=api_url,
                repo=repo,
            )
        except Exception as exc:
            print(f"[openround-worker] error processing job: {exc}", file=sys.stderr)
            job_id = None

        if job_id is None:
            wait_event.wait(poll_interval)


if __name__ == "__main__":
    run_forever()
