"""Core business logic and state transitions for OpenRound assessments."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tempfile
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from openround_core.contracts import LIMITS
from openround_core.store import get_conn, resolve_s3_uri, utc_now_iso

MAX_COMPRESSED_BYTES = LIMITS["max_compressed_size_bytes"]
MAX_FILES_COUNT = LIMITS["max_files"]


class ServiceError(Exception):
    """Structured HTTP-mapped service error."""

    def __init__(self, http_status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.message = message

    def to_payload(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message}}


def _parse_json_column(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _compute_file_sha256(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _count_zip_files(raw_zip: bytes) -> int:
    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        return sum(1 for info in zf.infolist() if not info.is_dir())


class AssessmentService:
    """Shared state machine used by both REST API (MCP) and HTML Dashboard."""

    def list_assessments(self, org_id: str | None = None) -> list[dict[str, Any]]:
        conn = get_conn()
        try:
            if org_id is not None:
                rows = conn.execute(
                    "SELECT assessment_id, org_id, created_by, title, current_revision, "
                    "status, locked_upload_id, created_at, updated_at "
                    "FROM assessments WHERE org_id = ? ORDER BY updated_at DESC, created_at DESC",
                    (org_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT assessment_id, org_id, created_by, title, current_revision, "
                    "status, locked_upload_id, created_at, updated_at "
                    "FROM assessments ORDER BY updated_at DESC, created_at DESC"
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def init_upload(
        self,
        *,
        sha256: str,
        size_bytes: int,
        files_count: int,
        base_url: str,
        assessment_id: str | None = None,
        source_type: str = "mcp",
        org_id: str = "org_local",
        created_by: str = "user_local",
        title: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(sha256, str) or not sha256.strip():
            raise ServiceError(400, "INVALID_REQUEST", "sha256 must be a non-empty string")
        sha256 = sha256.strip().lower()

        if not isinstance(size_bytes, int) or isinstance(size_bytes, bool) or size_bytes < 0:
            raise ServiceError(400, "INVALID_REQUEST", "size_bytes must be a non-negative integer")
        if not isinstance(files_count, int) or isinstance(files_count, bool) or files_count < 0:
            raise ServiceError(400, "INVALID_REQUEST", "files_count must be a non-negative integer")
        if source_type not in ("mcp", "web_zip"):
            raise ServiceError(400, "INVALID_REQUEST", "source_type must be 'mcp' or 'web_zip'")
        if size_bytes > MAX_COMPRESSED_BYTES:
            raise ServiceError(
                400,
                "SIZE_LIMIT_EXCEEDED",
                f"Compressed archive size {size_bytes} exceeds limit of {MAX_COMPRESSED_BYTES} bytes",
            )
        if files_count > MAX_FILES_COUNT:
            raise ServiceError(
                400,
                "FILE_COUNT_EXCEEDED",
                f"File count {files_count} exceeds limit of {MAX_FILES_COUNT}",
            )

        conn = get_conn()
        try:
            now = utc_now_iso()
            is_new = not assessment_id
            current_revision = 0

            if assessment_id:
                asmt = conn.execute(
                    "SELECT * FROM assessments WHERE assessment_id = ?",
                    (assessment_id,),
                ).fetchone()
                if asmt is None or asmt["org_id"] != org_id:
                    raise ServiceError(404, "ASSESSMENT_NOT_FOUND", f"Assessment '{assessment_id}' not found")
                if asmt["status"] == "locked_published":
                    raise ServiceError(
                        409,
                        "ASSESSMENT_LOCKED",
                        f"Assessment '{assessment_id}' is locked_published and immutable",
                    )

                current_revision = int(asmt["current_revision"])
                latest_upload = conn.execute(
                    "SELECT sha256 FROM assessment_uploads "
                    "WHERE assessment_id = ? AND status = 'uploaded' "
                    "ORDER BY revision DESC, created_at DESC LIMIT 1",
                    (assessment_id,),
                ).fetchone()
                if latest_upload and latest_upload["sha256"].lower() == sha256:
                    latest_ver = conn.execute(
                        "SELECT status FROM assessment_verifications "
                        "WHERE assessment_id = ? ORDER BY rowid DESC LIMIT 1",
                        (assessment_id,),
                    ).fetchone()
                    ver_status = latest_ver["status"] if latest_ver else asmt["status"]
                    if ver_status == "queued":
                        ver_status = "verifying"
                    return {
                        "assessment_id": assessment_id,
                        "revision": current_revision,
                        "status": "no_changes_detected",
                        "sha256": sha256,
                        "current_verification_status": ver_status,
                    }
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
                    (assessment_id, org_id, created_by, title, 0, "draft", None, now, now),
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
                    "uploading",
                    None,
                    now,
                ),
            )
            conn.commit()
            return {
                "assessment_id": assessment_id,
                "upload_id": upload_id,
                "revision": next_rev,
                "status": "uploading",
                "upload_url": f"{base_url}/v1/storage/upload/{upload_id}",
                "s3_archive_uri": s3_archive_uri,
            }
        finally:
            conn.close()

    def store_upload_bytes(self, upload_id: str, data: bytes) -> dict[str, Any]:
        conn = get_conn()
        try:
            upload = conn.execute(
                "SELECT * FROM assessment_uploads WHERE upload_id = ?",
                (upload_id,),
            ).fetchone()
            if upload is None:
                raise ServiceError(404, "UPLOAD_NOT_FOUND", f"Upload '{upload_id}' not found")
            if upload["status"] != "uploading":
                raise ServiceError(
                    409,
                    "INVALID_UPLOAD_STATE",
                    f"Upload '{upload_id}' has status '{upload['status']}' and cannot accept data",
                )
            if len(data) > MAX_COMPRESSED_BYTES:
                conn.execute(
                    "UPDATE assessment_uploads SET status = 'upload_failed', error_code = 'SIZE_LIMIT_EXCEEDED' "
                    "WHERE upload_id = ?",
                    (upload_id,),
                )
                conn.commit()
                raise ServiceError(
                    413,
                    "SIZE_LIMIT_EXCEEDED",
                    f"Archive exceeds maximum allowed size of {MAX_COMPRESSED_BYTES} bytes",
                )

            dest_path = resolve_s3_uri(upload["s3_archive_uri"])
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=dest_path.parent, delete=False) as tmp:
                tmp.write(data)
                tmp_path = Path(tmp.name)
            try:
                os.replace(tmp_path, dest_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
            return {"upload_id": upload_id, "bytes_written": len(data)}
        finally:
            conn.close()

    def mark_upload_failed(self, upload_id: str, error_code: str) -> None:
        conn = get_conn()
        try:
            conn.execute(
                "UPDATE assessment_uploads SET status = 'upload_failed', error_code = ? WHERE upload_id = ?",
                (error_code, upload_id),
            )
            conn.commit()
        finally:
            conn.close()

    def complete_upload(self, upload_id: str, org_id: str | None = None) -> dict[str, Any]:
        conn = get_conn()
        try:
            upload = conn.execute(
                "SELECT * FROM assessment_uploads WHERE upload_id = ?",
                (upload_id,),
            ).fetchone()
            if upload is None:
                raise ServiceError(404, "UPLOAD_NOT_FOUND", f"Upload '{upload_id}' not found")
            if org_id is not None:
                asmt = conn.execute(
                    "SELECT org_id FROM assessments WHERE assessment_id = ?",
                    (upload["assessment_id"],),
                ).fetchone()
                if asmt is None or asmt["org_id"] != org_id:
                    raise ServiceError(404, "UPLOAD_NOT_FOUND", f"Upload '{upload_id}' not found")
            if upload["status"] != "uploading":
                raise ServiceError(
                    409,
                    "INVALID_UPLOAD_STATE",
                    f"Upload '{upload_id}' has status '{upload['status']}' and cannot be completed",
                )

            dest_path = resolve_s3_uri(upload["s3_archive_uri"])
            if not dest_path.is_file():
                conn.execute(
                    "UPDATE assessment_uploads SET status = 'upload_failed', error_code = 'ARCHIVE_NOT_FOUND' "
                    "WHERE upload_id = ?",
                    (upload_id,),
                )
                conn.commit()
                raise ServiceError(400, "ARCHIVE_NOT_FOUND", "Uploaded archive was not found in local S3 storage")

            actual_sha256, actual_size = _compute_file_sha256(dest_path)
            if actual_sha256.lower() != upload["sha256"].lower():
                conn.execute(
                    "UPDATE assessment_uploads SET status = 'upload_failed', error_code = 'CHECKSUM_MISMATCH' "
                    "WHERE upload_id = ?",
                    (upload_id,),
                )
                conn.commit()
                raise ServiceError(
                    400,
                    "CHECKSUM_MISMATCH",
                    f"Expected sha256 {upload['sha256']}, got {actual_sha256}",
                )

            now = utc_now_iso()
            assessment_id = upload["assessment_id"]
            revision = int(upload["revision"])

            conn.execute(
                "UPDATE assessment_uploads SET status = 'uploaded', size_bytes = ?, error_code = NULL "
                "WHERE upload_id = ?",
                (actual_size, upload_id),
            )
            conn.execute(
                "UPDATE assessments SET current_revision = ?, status = 'draft', updated_at = ? "
                "WHERE assessment_id = ?",
                (revision, now, assessment_id),
            )
            conn.execute(
                "UPDATE assessment_verifications SET status = 'superseded', finished_at = COALESCE(finished_at, ?) "
                "WHERE assessment_id = ? AND status IN ('queued', 'verifying')",
                (now, assessment_id),
            )
            conn.commit()
            return {
                "assessment_id": assessment_id,
                "upload_id": upload_id,
                "revision": revision,
                "status": "uploaded",
                "sha256": upload["sha256"],
                "compressed_size_bytes": actual_size,
                "s3_archive_uri": upload["s3_archive_uri"],
                "next_step": f"Call verify_assessment with assessment_id='{assessment_id}'.",
            }
        finally:
            conn.close()

    def enqueue_verification(self, assessment_id: str, base_url: str, org_id: str | None = None) -> dict[str, Any]:
        conn = get_conn()
        try:
            asmt = conn.execute(
                "SELECT * FROM assessments WHERE assessment_id = ?",
                (assessment_id,),
            ).fetchone()
            if asmt is None or (org_id is not None and asmt["org_id"] != org_id):
                raise ServiceError(404, "ASSESSMENT_NOT_FOUND", f"Assessment '{assessment_id}' not found")
            if asmt["status"] == "locked_published":
                raise ServiceError(
                    409,
                    "ASSESSMENT_LOCKED",
                    f"Assessment '{assessment_id}' is already locked_published",
                )

            revision = int(asmt["current_revision"])
            upload = conn.execute(
                "SELECT * FROM assessment_uploads "
                "WHERE assessment_id = ? AND revision = ? AND status = 'uploaded' "
                "ORDER BY created_at DESC LIMIT 1",
                (assessment_id, revision),
            ).fetchone()
            if upload is None:
                raise ServiceError(
                    409,
                    "NO_UPLOAD_READY",
                    f"No completed upload found for assessment '{assessment_id}' revision {revision}",
                )

            now = utc_now_iso()
            verification_id = f"ver_{uuid.uuid4().hex[:8]}"

            conn.execute(
                "UPDATE assessment_verifications SET status = 'superseded', finished_at = COALESCE(finished_at, ?) "
                "WHERE assessment_id = ? AND status IN ('queued', 'verifying')",
                (now, assessment_id),
            )
            conn.execute(
                "INSERT INTO assessment_verifications "
                "(verification_id, assessment_id, upload_id, revision, status, current_gate, "
                "failed_gate, error_code, checks_json, errors_json, logs_tail, preview_url, started_at, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    verification_id,
                    assessment_id,
                    upload["upload_id"],
                    revision,
                    "queued",
                    "HYGIENE_GATE",
                    None,
                    None,
                    None,
                    None,
                    None,
                    f"{base_url}/assessments/{assessment_id}/preview",
                    None,
                    None,
                ),
            )
            conn.execute(
                "UPDATE assessments SET status = 'verifying', updated_at = ? WHERE assessment_id = ?",
                (now, assessment_id),
            )
            conn.commit()
            return {
                "assessment_id": assessment_id,
                "verification_id": verification_id,
                "revision": revision,
                "status": "verifying",
                "poll_interval_sec": 2,
            }
        finally:
            conn.close()

    def get_status_payload(self, assessment_id: str, base_url: str, org_id: str | None = None) -> dict[str, Any]:
        conn = get_conn()
        try:
            asmt = conn.execute(
                "SELECT * FROM assessments WHERE assessment_id = ?",
                (assessment_id,),
            ).fetchone()
            if asmt is None or (org_id is not None and asmt["org_id"] != org_id):
                raise ServiceError(404, "ASSESSMENT_NOT_FOUND", f"Assessment '{assessment_id}' not found")

            revision = int(asmt["current_revision"])
            ver = conn.execute(
                "SELECT * FROM assessment_verifications "
                "WHERE assessment_id = ? AND revision = ? ORDER BY rowid DESC LIMIT 1",
                (assessment_id, revision),
            ).fetchone()
            if ver is None:
                ver = conn.execute(
                    "SELECT * FROM assessment_verifications "
                    "WHERE assessment_id = ? ORDER BY rowid DESC LIMIT 1",
                    (assessment_id,),
                ).fetchone()

            if asmt["status"] == "locked_published":
                effective_status = "locked_published"
            elif ver is not None and int(ver["revision"]) == revision:
                effective_status = "verifying" if ver["status"] in ("queued", "verifying") else ver["status"]
            else:
                effective_status = asmt["status"]

            preview_url = (ver["preview_url"] if ver and ver["preview_url"] else None) or (
                f"{base_url}/assessments/{assessment_id}/preview"
            )
            return {
                "assessment_id": assessment_id,
                "title": asmt["title"],
                "revision": revision,
                "status": effective_status,
                "verification_id": ver["verification_id"] if ver else None,
                "current_gate": ver["current_gate"] if ver else None,
                "checks": _parse_json_column(ver["checks_json"] if ver else None, None),
                "failed_gate": ver["failed_gate"] if ver else None,
                "error_code": ver["error_code"] if ver else None,
                "errors": _parse_json_column(ver["errors_json"] if ver else None, []),
                "logs_tail": ver["logs_tail"] if ver else None,
                "preview_url": preview_url,
                "dashboard_lock_url": f"{base_url}/assessments/{assessment_id}/preview",
                "locked_upload_id": asmt["locked_upload_id"],
            }
        finally:
            conn.close()

    def lock_assessment(self, assessment_id: str, org_id: str | None = None) -> dict[str, Any]:
        conn = get_conn()
        try:
            asmt = conn.execute(
                "SELECT * FROM assessments WHERE assessment_id = ?",
                (assessment_id,),
            ).fetchone()
            if asmt is None or (org_id is not None and asmt["org_id"] != org_id):
                raise ServiceError(404, "ASSESSMENT_NOT_FOUND", f"Assessment '{assessment_id}' not found")
            if asmt["status"] == "locked_published":
                raise ServiceError(409, "ASSESSMENT_LOCKED", f"Assessment '{assessment_id}' is already locked")

            revision = int(asmt["current_revision"])
            ver = conn.execute(
                "SELECT * FROM assessment_verifications "
                "WHERE assessment_id = ? AND revision = ? ORDER BY rowid DESC LIMIT 1",
                (assessment_id, revision),
            ).fetchone()
            is_verified = asmt["status"] == "verified" or (ver is not None and ver["status"] == "verified")
            if not is_verified:
                raise ServiceError(
                    409,
                    "ASSESSMENT_NOT_VERIFIED",
                    f"Assessment '{assessment_id}' must have status 'verified' before locking",
                )

            locked_upload_id = ver["upload_id"] if ver else None
            if not locked_upload_id:
                upl = conn.execute(
                    "SELECT upload_id FROM assessment_uploads "
                    "WHERE assessment_id = ? AND revision = ? AND status = 'uploaded' "
                    "ORDER BY created_at DESC LIMIT 1",
                    (assessment_id, revision),
                ).fetchone()
                locked_upload_id = upl["upload_id"] if upl else None

            now = utc_now_iso()
            conn.execute(
                "UPDATE assessments SET status = 'locked_published', locked_upload_id = ?, updated_at = ? "
                "WHERE assessment_id = ?",
                (locked_upload_id, now, assessment_id),
            )
            conn.commit()
            return {
                "assessment_id": assessment_id,
                "status": "locked_published",
                "locked_upload_id": locked_upload_id,
            }
        finally:
            conn.close()

    def ingest_dashboard_zip(
        self,
        *,
        archive_bytes: bytes,
        base_url: str,
        assessment_id: str | None = None,
    ) -> str:
        """Run the unified upload -> complete -> verify pipeline for browser .zip uploads."""
        if not archive_bytes:
            raise ServiceError(400, "EMPTY_UPLOAD", "No .zip archive uploaded.")
        if len(archive_bytes) > MAX_COMPRESSED_BYTES:
            raise ServiceError(413, "SIZE_LIMIT_EXCEEDED", "Archive exceeds 50 MB limit.")

        try:
            files_count = _count_zip_files(archive_bytes)
        except zipfile.BadZipFile as exc:
            raise ServiceError(400, "INVALID_ARCHIVE", "Uploaded file is not a valid .zip archive.") from exc

        sha256 = hashlib.sha256(archive_bytes).hexdigest()
        init_res = self.init_upload(
            sha256=sha256,
            size_bytes=len(archive_bytes),
            files_count=files_count,
            base_url=base_url,
            assessment_id=assessment_id,
            source_type="web_zip",
            created_by="web_user",
        )
        aid = init_res["assessment_id"]
        if init_res.get("status") == "no_changes_detected":
            return aid

        self.store_upload_bytes(init_res["upload_id"], archive_bytes)
        self.complete_upload(init_res["upload_id"])
        self.enqueue_verification(aid, base_url)
        return aid

    def cleanup_expired_artifacts(self, retention_days: int = 14) -> dict[str, int]:
        """Delete unreferenced upload archives older than retention_days and archive stale drafts."""
        cutoff_iso = (
            (datetime.now(timezone.utc) - timedelta(days=retention_days))
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        deleted_uploads = 0
        archived_assessments = 0
        conn = get_conn()
        try:
            stale_uploads = conn.execute(
                """
                SELECT u.upload_id, u.assessment_id, u.s3_archive_uri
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

            for row in stale_uploads:
                try:
                    archive_path = resolve_s3_uri(row["s3_archive_uri"])
                    if archive_path.parent.is_dir():
                        shutil.rmtree(archive_path.parent, ignore_errors=True)
                except ValueError:
                    pass
                conn.execute(
                    "DELETE FROM assessment_verifications WHERE upload_id = ?",
                    (row["upload_id"],),
                )
                conn.execute(
                    "DELETE FROM assessment_uploads WHERE upload_id = ?",
                    (row["upload_id"],),
                )
                deleted_uploads += 1

            stale_drafts = conn.execute(
                """
                SELECT assessment_id FROM assessments
                WHERE status IN ('draft', 'failed')
                  AND updated_at < ?
                  AND assessment_id NOT IN (SELECT DISTINCT assessment_id FROM assessment_uploads)
                """,
                (cutoff_iso,),
            ).fetchall()
            now = utc_now_iso()
            for row in stale_drafts:
                conn.execute(
                    "UPDATE assessments SET status = 'archived', updated_at = ? WHERE assessment_id = ?",
                    (now, row["assessment_id"]),
                )
                archived_assessments += 1

            conn.commit()
            return {
                "deleted_uploads": deleted_uploads,
                "archived_assessments": archived_assessments,
            }
        finally:
            conn.close()
