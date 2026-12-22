"""Role-segregated repository protocols and SQLite implementation for OpenRound."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Protocol, runtime_checkable

from openround_core.models import (
    Assessment,
    AssessmentStatus,
    AssessmentUpload,
    EntityNotFoundError,
    InvalidStateError,
    UploadInitResult,
    UploadStatus,
    VerificationJob,
    VerificationJobClaim,
    VerificationStatus,
)
from openround_core.store import get_conn

_ASSESSMENT_COLS = (
    "assessment_id, org_id, created_by, title, current_revision, "
    "status, locked_upload_id, created_at, updated_at"
)


def _parse_json_column(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _row_to_assessment(row: sqlite3.Row) -> Assessment:
    return Assessment(
        assessment_id=row["assessment_id"],
        org_id=row["org_id"],
        created_by=row["created_by"],
        title=row["title"],
        current_revision=int(row["current_revision"]),
        status=AssessmentStatus(row["status"]),
        locked_upload_id=row["locked_upload_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_upload(row: sqlite3.Row) -> AssessmentUpload:
    return AssessmentUpload(
        upload_id=row["upload_id"],
        assessment_id=row["assessment_id"],
        revision=int(row["revision"]),
        source_type=row["source_type"],
        s3_archive_uri=row["s3_archive_uri"],
        sha256=row["sha256"],
        size_bytes=int(row["size_bytes"]),
        files_count=int(row["files_count"]),
        status=UploadStatus(row["status"]),
        error_code=row["error_code"],
        created_at=row["created_at"],
    )


def _row_to_verification(row: sqlite3.Row) -> VerificationJob:
    keys = row.keys()
    return VerificationJob(
        verification_id=row["verification_id"],
        assessment_id=row["assessment_id"],
        upload_id=row["upload_id"],
        revision=int(row["revision"]),
        status=VerificationStatus(row["status"]),
        current_gate=row["current_gate"],
        failed_gate=row["failed_gate"],
        error_code=row["error_code"],
        checks=_parse_json_column(row["checks_json"], None),
        errors=_parse_json_column(row["errors_json"], []),
        logs_tail=row["logs_tail"],
        preview_url=row["preview_url"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        worker_id=row["worker_id"] if "worker_id" in keys else None,
        lease_expires_at=row["lease_expires_at"] if "lease_expires_at" in keys else None,
    )


@runtime_checkable
class AssessmentRepository(Protocol):
    """Control-plane repository interface consumed by AssessmentService."""

    def list_assessments(self, org_id: str | None = None) -> list[Assessment]:
        ...

    def init_upload(
        self,
        *,
        sha256: str,
        size_bytes: int,
        files_count: int,
        assessment_id: str | None,
        source_type: str,
        org_id: str,
        created_by: str,
        title: str | None,
        now_iso: str,
    ) -> UploadInitResult:
        ...

    def get_upload(self, upload_id: str, org_id: str | None = None) -> AssessmentUpload | None:
        ...

    def mark_upload_failed(
        self,
        upload_id: str,
        error_code: str,
        org_id: str | None = None,
    ) -> None:
        ...

    def complete_upload(
        self,
        *,
        upload_id: str,
        actual_size: int,
        now_iso: str,
    ) -> tuple[Assessment, AssessmentUpload]:
        ...

    def enqueue_verification(
        self,
        *,
        assessment_id: str,
        preview_url: str,
        now_iso: str,
        org_id: str | None = None,
    ) -> VerificationJob:
        ...

    def get_status_snapshot(
        self,
        assessment_id: str,
        org_id: str | None = None,
    ) -> tuple[Assessment, VerificationJob | None] | None:
        ...

    def lock_assessment(
        self,
        assessment_id: str,
        *,
        now_iso: str,
        org_id: str | None = None,
    ) -> Assessment:
        ...

    def cleanup_expired_artifacts(
        self,
        *,
        cutoff_iso: str,
        now_iso: str,
    ) -> tuple[list[AssessmentUpload], int]:
        ...


@runtime_checkable
class VerificationQueueRepository(Protocol):
    """Background worker repository interface consumed by runner.worker."""

    def claim_next_job(
        self,
        *,
        worker_id: str,
        now_iso: str,
        lease_expires_at: str,
    ) -> VerificationJobClaim | None:
        ...

    def update_current_gate(
        self,
        verification_id: str,
        *,
        gate_name: str,
        lease_expires_at: str,
    ) -> None:
        ...

    def renew_lease(
        self,
        verification_id: str,
        *,
        lease_expires_at: str,
    ) -> None:
        ...

    def is_job_cancelled(self, verification_id: str) -> bool:
        ...

    def complete_job(
        self,
        *,
        verification_id: str,
        assessment_id: str,
        revision: int,
        result: dict[str, Any],
        preview_url: str | None,
        finished_at: str,
    ) -> bool:
        ...


class SQLiteAssessmentRepository:
    """Shared SQLite implementation satisfying both control-plane and runner protocols."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        storage_dir: str | Path | None = None,
    ) -> None:
        self._db_path = db_path
        self._storage_dir = storage_dir

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = get_conn(db_path=self._db_path, storage_dir=self._storage_dir)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        conn = get_conn(
            db_path=self._db_path,
            storage_dir=self._storage_dir,
            autocommit_transactions=True,
        )
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        finally:
            conn.close()

    @staticmethod
    def _fetch_assessment(
        conn: sqlite3.Connection,
        assessment_id: str,
        org_id: str | None = None,
    ) -> Assessment | None:
        row = conn.execute(
            f"SELECT {_ASSESSMENT_COLS} FROM assessments WHERE assessment_id = ?",
            (assessment_id,),
        ).fetchone()
        if row is None:
            return None
        asmt = _row_to_assessment(row)
        if org_id is not None and asmt.org_id != org_id:
            return None
        return asmt

    @staticmethod
    def _fetch_latest_verification(
        conn: sqlite3.Connection,
        assessment_id: str,
        revision: int | None = None,
    ) -> VerificationJob | None:
        if revision is not None:
            row = conn.execute(
                "SELECT * FROM assessment_verifications "
                "WHERE assessment_id = ? AND revision = ? ORDER BY rowid DESC LIMIT 1",
                (assessment_id, revision),
            ).fetchone()
            if row is not None:
                return _row_to_verification(row)
        row = conn.execute(
            "SELECT * FROM assessment_verifications "
            "WHERE assessment_id = ? ORDER BY rowid DESC LIMIT 1",
            (assessment_id,),
        ).fetchone()
        return _row_to_verification(row) if row is not None else None

    @staticmethod
    def _supersede_active_verifications(
        conn: sqlite3.Connection,
        assessment_id: str,
        now_iso: str,
    ) -> None:
        conn.execute(
            "UPDATE assessment_verifications SET status = 'superseded', finished_at = COALESCE(finished_at, ?) "
            "WHERE assessment_id = ? AND status IN ('queued', 'verifying')",
            (now_iso, assessment_id),
        )

    def list_assessments(self, org_id: str | None = None) -> list[Assessment]:
        with self._read_conn() as conn:
            if org_id is not None:
                rows = conn.execute(
                    f"SELECT {_ASSESSMENT_COLS} FROM assessments "
                    "WHERE org_id = ? ORDER BY updated_at DESC, created_at DESC",
                    (org_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {_ASSESSMENT_COLS} FROM assessments "
                    "ORDER BY updated_at DESC, created_at DESC"
                ).fetchall()
            return [_row_to_assessment(r) for r in rows]

    def init_upload(
        self,
        *,
        sha256: str,
        size_bytes: int,
        files_count: int,
        assessment_id: str | None,
        source_type: str,
        org_id: str,
        created_by: str,
        title: str | None,
        now_iso: str,
    ) -> UploadInitResult:
        with self._write_tx() as conn:
            is_new = not assessment_id
            current_revision = 0

            if assessment_id:
                asmt = self._fetch_assessment(conn, assessment_id, org_id=org_id)
                if asmt is None:
                    raise EntityNotFoundError("ASSESSMENT_NOT_FOUND", f"Assessment '{assessment_id}' not found")
                asmt.ensure_mutable(reason="is locked_published and immutable")
                current_revision = asmt.current_revision

                latest_upload_row = conn.execute(
                    "SELECT sha256 FROM assessment_uploads "
                    "WHERE assessment_id = ? AND status = 'uploaded' "
                    "ORDER BY revision DESC, created_at DESC LIMIT 1",
                    (assessment_id,),
                ).fetchone()
                if latest_upload_row and latest_upload_row["sha256"].lower() == sha256:
                    latest_ver_row = conn.execute(
                        "SELECT * FROM assessment_verifications "
                        "WHERE assessment_id = ? AND revision = ? ORDER BY rowid DESC LIMIT 1",
                        (assessment_id, current_revision),
                    ).fetchone()
                    latest_ver = _row_to_verification(latest_ver_row) if latest_ver_row is not None else None
                    ver_status = latest_ver.effective_status() if latest_ver else asmt.status.value
                    return UploadInitResult(
                        assessment_id=assessment_id,
                        revision=current_revision,
                        deduplicated=True,
                        sha256=sha256,
                        current_verification_status=ver_status,
                    )
            else:
                assessment_id = f"asmt_{uuid.uuid4().hex[:8]}"

            next_rev = current_revision + 1
            upload_id = f"upl_{uuid.uuid4().hex[:8]}"
            ext = "zip" if source_type == "web_zip" else "tar.gz"
            s3_archive_uri = f"local-s3://{assessment_id}/uploads/{upload_id}/archive.{ext}"

            if is_new:
                conn.execute(
                    "INSERT INTO assessments "
                    "(assessment_id, org_id, created_by, title, current_revision, status, locked_upload_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (assessment_id, org_id, created_by, title, 0, AssessmentStatus.DRAFT.value, None, now_iso, now_iso),
                )
            elif isinstance(title, str) and title.strip() and not asmt.title:
                conn.execute(
                    "UPDATE assessments SET title = ?, updated_at = ? WHERE assessment_id = ?",
                    (title.strip(), now_iso, assessment_id),
                )

            conn.execute(
                "INSERT INTO assessment_uploads "
                "(upload_id, assessment_id, revision, source_type, s3_archive_uri, sha256, size_bytes, files_count, status, error_code, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    upload_id,
                    assessment_id,
                    next_rev,
                    source_type,
                    s3_archive_uri,
                    sha256,
                    size_bytes,
                    files_count,
                    UploadStatus.UPLOADING.value,
                    None,
                    now_iso,
                ),
            )
            return UploadInitResult(
                assessment_id=assessment_id,
                revision=next_rev,
                deduplicated=False,
                sha256=sha256,
                upload_id=upload_id,
                s3_archive_uri=s3_archive_uri,
            )

    def get_upload(self, upload_id: str, org_id: str | None = None) -> AssessmentUpload | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM assessment_uploads WHERE upload_id = ?",
                (upload_id,),
            ).fetchone()
            if row is None:
                return None
            upload = _row_to_upload(row)
            if org_id is not None:
                asmt = self._fetch_assessment(conn, upload.assessment_id, org_id=org_id)
                if asmt is None:
                    return None
            return upload

    def mark_upload_failed(
        self,
        upload_id: str,
        error_code: str,
        org_id: str | None = None,
    ) -> None:
        with self._write_tx() as conn:
            if org_id is not None:
                row = conn.execute(
                    "SELECT a.org_id FROM assessment_uploads u "
                    "JOIN assessments a ON a.assessment_id = u.assessment_id "
                    "WHERE u.upload_id = ?",
                    (upload_id,),
                ).fetchone()
                if row is None or row["org_id"] != org_id:
                    return
            conn.execute(
                "UPDATE assessment_uploads SET status = 'upload_failed', error_code = ? "
                "WHERE upload_id = ? AND status = 'uploading'",
                (error_code, upload_id),
            )

    def complete_upload(
        self,
        *,
        upload_id: str,
        actual_size: int,
        now_iso: str,
    ) -> tuple[Assessment, AssessmentUpload]:
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM assessment_uploads WHERE upload_id = ?",
                (upload_id,),
            ).fetchone()
            if row is None:
                raise EntityNotFoundError("UPLOAD_NOT_FOUND", f"Upload '{upload_id}' not found")
            upload = _row_to_upload(row)
            upload.ensure_accepting_data(action="be completed")

            conn.execute(
                "UPDATE assessment_uploads SET status = 'uploaded', size_bytes = ?, error_code = NULL "
                "WHERE upload_id = ?",
                (actual_size, upload_id),
            )
            conn.execute(
                "UPDATE assessments SET current_revision = ?, status = 'draft', updated_at = ? "
                "WHERE assessment_id = ?",
                (upload.revision, now_iso, upload.assessment_id),
            )
            self._supersede_active_verifications(conn, upload.assessment_id, now_iso)

            asmt = self._fetch_assessment(conn, upload.assessment_id)
            updated_upload_row = conn.execute(
                "SELECT * FROM assessment_uploads WHERE upload_id = ?",
                (upload_id,),
            ).fetchone()
            assert asmt is not None and updated_upload_row is not None
            return asmt, _row_to_upload(updated_upload_row)

    def enqueue_verification(
        self,
        *,
        assessment_id: str,
        preview_url: str,
        now_iso: str,
        org_id: str | None = None,
    ) -> VerificationJob:
        with self._write_tx() as conn:
            asmt = self._fetch_assessment(conn, assessment_id, org_id=org_id)
            if asmt is None:
                raise EntityNotFoundError("ASSESSMENT_NOT_FOUND", f"Assessment '{assessment_id}' not found")
            asmt.ensure_mutable(reason="is already locked_published")

            revision = asmt.current_revision
            upload_row = conn.execute(
                "SELECT * FROM assessment_uploads "
                "WHERE assessment_id = ? AND revision = ? AND status = 'uploaded' "
                "ORDER BY created_at DESC LIMIT 1",
                (assessment_id, revision),
            ).fetchone()
            if upload_row is None:
                raise InvalidStateError(
                    "NO_UPLOAD_READY",
                    f"No completed upload found for assessment '{assessment_id}' revision {revision}",
                )

            verification_id = f"ver_{uuid.uuid4().hex[:8]}"
            self._supersede_active_verifications(conn, assessment_id, now_iso)
            conn.execute(
                "INSERT INTO assessment_verifications "
                "(verification_id, assessment_id, upload_id, revision, status, current_gate, "
                "failed_gate, error_code, checks_json, errors_json, logs_tail, preview_url, started_at, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    verification_id,
                    assessment_id,
                    upload_row["upload_id"],
                    revision,
                    VerificationStatus.QUEUED.value,
                    "HYGIENE_GATE",
                    None,
                    None,
                    None,
                    None,
                    None,
                    preview_url,
                    None,
                    None,
                ),
            )
            conn.execute(
                "UPDATE assessments SET status = 'verifying', updated_at = ? WHERE assessment_id = ?",
                (now_iso, assessment_id),
            )
            ver_row = conn.execute(
                "SELECT * FROM assessment_verifications WHERE verification_id = ?",
                (verification_id,),
            ).fetchone()
            assert ver_row is not None
            return _row_to_verification(ver_row)

    def get_status_snapshot(
        self,
        assessment_id: str,
        org_id: str | None = None,
    ) -> tuple[Assessment, VerificationJob | None] | None:
        with self._read_conn() as conn:
            asmt = self._fetch_assessment(conn, assessment_id, org_id=org_id)
            if asmt is None:
                return None
            ver = self._fetch_latest_verification(conn, assessment_id, revision=asmt.current_revision)
            return asmt, ver

    def lock_assessment(
        self,
        assessment_id: str,
        *,
        now_iso: str,
        org_id: str | None = None,
    ) -> Assessment:
        with self._write_tx() as conn:
            asmt = self._fetch_assessment(conn, assessment_id, org_id=org_id)
            if asmt is None:
                raise EntityNotFoundError("ASSESSMENT_NOT_FOUND", f"Assessment '{assessment_id}' not found")
            asmt.ensure_mutable(reason="is already locked")

            ver_row = conn.execute(
                "SELECT * FROM assessment_verifications "
                "WHERE assessment_id = ? AND revision = ? ORDER BY rowid DESC LIMIT 1",
                (assessment_id, asmt.current_revision),
            ).fetchone()
            ver = _row_to_verification(ver_row) if ver_row is not None else None
            if not asmt.can_lock(ver):
                raise InvalidStateError(
                    "ASSESSMENT_NOT_VERIFIED",
                    f"Assessment '{assessment_id}' must have status 'verified' before locking",
                )

            locked_upload_id = ver.upload_id if ver else None
            if not locked_upload_id:
                upl = conn.execute(
                    "SELECT upload_id FROM assessment_uploads "
                    "WHERE assessment_id = ? AND revision = ? AND status = 'uploaded' "
                    "ORDER BY created_at DESC LIMIT 1",
                    (assessment_id, asmt.current_revision),
                ).fetchone()
                locked_upload_id = upl["upload_id"] if upl else None

            conn.execute(
                "UPDATE assessments SET status = 'locked_published', locked_upload_id = ?, updated_at = ? "
                "WHERE assessment_id = ?",
                (locked_upload_id, now_iso, assessment_id),
            )
            locked = self._fetch_assessment(conn, assessment_id)
            assert locked is not None
            return locked

    def cleanup_expired_artifacts(
        self,
        *,
        cutoff_iso: str,
        now_iso: str,
    ) -> tuple[list[AssessmentUpload], int]:
        with self._write_tx() as conn:
            stale_rows = conn.execute(
                """
                SELECT u.*
                FROM assessment_uploads u
                JOIN assessments a ON a.assessment_id = u.assessment_id
                WHERE u.created_at < ?
                  AND a.status != 'locked_published'
                  AND (a.locked_upload_id IS NULL OR a.locked_upload_id != u.upload_id)
                  AND u.upload_id NOT IN (
                      SELECT upload_id FROM assessment_verifications
                      WHERE status IN ('queued', 'verifying')
                  )
                """,
                (cutoff_iso,),
            ).fetchall()

            purged_uploads = [_row_to_upload(r) for r in stale_rows]
            for upload in purged_uploads:
                conn.execute(
                    "DELETE FROM assessment_verifications WHERE upload_id = ?",
                    (upload.upload_id,),
                )
                conn.execute(
                    "DELETE FROM assessment_uploads WHERE upload_id = ?",
                    (upload.upload_id,),
                )

            stale_drafts = conn.execute(
                """
                SELECT assessment_id FROM assessments
                WHERE status IN ('draft', 'failed', 'verified')
                  AND updated_at < ?
                  AND assessment_id NOT IN (SELECT DISTINCT assessment_id FROM assessment_uploads)
                """,
                (cutoff_iso,),
            ).fetchall()
            archived_assessments = 0
            for row in stale_drafts:
                conn.execute(
                    "UPDATE assessments SET status = 'archived', updated_at = ? WHERE assessment_id = ?",
                    (now_iso, row["assessment_id"]),
                )
                archived_assessments += 1

            return purged_uploads, archived_assessments

    # --- VerificationQueueRepository (runner) ---

    @staticmethod
    def _reap_expired_leases(conn: sqlite3.Connection, now_iso: str) -> None:
        expired = conn.execute(
            "SELECT verification_id, assessment_id, revision FROM assessment_verifications "
            "WHERE status = 'verifying' AND lease_expires_at IS NOT NULL AND lease_expires_at < ?",
            (now_iso,),
        ).fetchall()
        for row in expired:
            conn.execute(
                "UPDATE assessment_verifications "
                "SET status = 'failed', failed_gate = COALESCE(current_gate, 'SETUP_OR_DOCKER_GATE'), "
                "error_code = 'WORKER_LEASE_EXPIRED', "
                "errors_json = ?, finished_at = ? WHERE verification_id = ? AND status = 'verifying'",
                (json.dumps(["Verification worker lease expired"]), now_iso, row["verification_id"]),
            )
            conn.execute(
                "UPDATE assessments SET status = 'failed', updated_at = ? "
                "WHERE assessment_id = ? AND current_revision = ? AND status = 'verifying'",
                (now_iso, row["assessment_id"], row["revision"]),
            )

    def claim_next_job(
        self,
        *,
        worker_id: str,
        now_iso: str,
        lease_expires_at: str,
    ) -> VerificationJobClaim | None:
        with self._write_tx() as conn:
            self._reap_expired_leases(conn, now_iso)
            job_row = conn.execute(
                "SELECT * FROM assessment_verifications "
                "WHERE status = 'queued' "
                "ORDER BY rowid ASC LIMIT 1"
            ).fetchone()
            if job_row is None:
                return None

            verification_id = job_row["verification_id"]
            cur = conn.execute(
                "UPDATE assessment_verifications "
                "SET status = 'verifying', current_gate = 'HYGIENE_GATE', started_at = ?, "
                "worker_id = ?, lease_expires_at = ? "
                "WHERE verification_id = ? AND status = 'queued'",
                (now_iso, worker_id, lease_expires_at, verification_id),
            )
            if cur.rowcount != 1:
                return None

            claimed_row = conn.execute(
                "SELECT * FROM assessment_verifications WHERE verification_id = ?",
                (verification_id,),
            ).fetchone()
            upload_row = conn.execute(
                "SELECT * FROM assessment_uploads WHERE upload_id = ?",
                (job_row["upload_id"],),
            ).fetchone()
            assert claimed_row is not None
            return VerificationJobClaim(
                job=_row_to_verification(claimed_row),
                upload=_row_to_upload(upload_row) if upload_row is not None else None,
            )

    def update_current_gate(
        self,
        verification_id: str,
        *,
        gate_name: str,
        lease_expires_at: str,
    ) -> None:
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE assessment_verifications SET current_gate = ?, lease_expires_at = ? "
                "WHERE verification_id = ? AND status = 'verifying'",
                (gate_name, lease_expires_at, verification_id),
            )

    def renew_lease(
        self,
        verification_id: str,
        *,
        lease_expires_at: str,
    ) -> None:
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE assessment_verifications SET lease_expires_at = ? "
                "WHERE verification_id = ? AND status = 'verifying'",
                (lease_expires_at, verification_id),
            )

    def is_job_cancelled(self, verification_id: str) -> bool:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT status FROM assessment_verifications WHERE verification_id = ?",
                (verification_id,),
            ).fetchone()
            return row is None or row["status"] != VerificationStatus.VERIFYING.value

    def complete_job(
        self,
        *,
        verification_id: str,
        assessment_id: str,
        revision: int,
        result: dict[str, Any],
        preview_url: str | None,
        finished_at: str,
    ) -> bool:
        status = result["status"]
        with self._write_tx() as conn:
            ver_row = conn.execute(
                "SELECT status FROM assessment_verifications WHERE verification_id = ?",
                (verification_id,),
            ).fetchone()
            if ver_row is None or ver_row["status"] != VerificationStatus.VERIFYING.value:
                return False

            asmt_row = conn.execute(
                "SELECT current_revision, status FROM assessments WHERE assessment_id = ?",
                (assessment_id,),
            ).fetchone()
            if asmt_row is not None:
                current_rev = asmt_row["current_revision"]
                if current_rev is not None and int(current_rev) > revision:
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

            if asmt_row is not None and asmt_row["status"] != AssessmentStatus.LOCKED_PUBLISHED.value:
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
            return True
