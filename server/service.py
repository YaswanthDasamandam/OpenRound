"""Core business logic and state transitions for OpenRound assessments."""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import tempfile
import zipfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from openround_core.contracts import LIMITS
from openround_core.models import EntityNotFoundError, InvalidStateError
from openround_core.repository import AssessmentRepository, SQLiteAssessmentRepository
from openround_core.store import resolve_s3_uri, utc_now_iso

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


@contextmanager
def _map_repo_errors() -> Iterator[None]:
    """Translate domain repository exceptions into HTTP-mapped ServiceErrors."""
    try:
        yield
    except EntityNotFoundError as exc:
        raise ServiceError(404, exc.code, exc.message) from exc
    except InvalidStateError as exc:
        raise ServiceError(409, exc.code, exc.message) from exc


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

    def __init__(self, repo: AssessmentRepository | None = None) -> None:
        self._repo: AssessmentRepository = repo or SQLiteAssessmentRepository()

    def list_assessments(self, org_id: str | None = None) -> list[dict[str, Any]]:
        return [asmt.to_summary_dict() for asmt in self._repo.list_assessments(org_id=org_id)]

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
        normalized_sha = sha256.strip().lower()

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

        with _map_repo_errors():
            res = self._repo.init_upload(
                sha256=normalized_sha,
                size_bytes=size_bytes,
                files_count=files_count,
                assessment_id=assessment_id,
                source_type=source_type,
                org_id=org_id,
                created_by=created_by,
                title=title,
                now_iso=utc_now_iso(),
            )

        if res.deduplicated:
            return {
                "assessment_id": res.assessment_id,
                "revision": res.revision,
                "status": "no_changes_detected",
                "sha256": res.sha256,
                "current_verification_status": res.current_verification_status,
            }

        return {
            "assessment_id": res.assessment_id,
            "upload_id": res.upload_id,
            "revision": res.revision,
            "status": "uploading",
            "upload_url": f"{base_url}/v1/storage/upload/{res.upload_id}",
            "s3_archive_uri": res.s3_archive_uri,
        }

    def store_upload_bytes(self, upload_id: str, data: bytes, org_id: str | None = None) -> dict[str, Any]:
        upload = self._repo.get_upload(upload_id, org_id=org_id)
        if upload is None:
            raise ServiceError(404, "UPLOAD_NOT_FOUND", f"Upload '{upload_id}' not found")
        with _map_repo_errors():
            upload.ensure_accepting_data(action="accept data")

        if len(data) > MAX_COMPRESSED_BYTES:
            self._repo.mark_upload_failed(upload_id, "SIZE_LIMIT_EXCEEDED", org_id=org_id)
            raise ServiceError(
                413,
                "SIZE_LIMIT_EXCEEDED",
                f"Archive exceeds maximum allowed size of {MAX_COMPRESSED_BYTES} bytes",
            )

        dest_path = resolve_s3_uri(upload.s3_archive_uri)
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

    def mark_upload_failed(self, upload_id: str, error_code: str, org_id: str | None = None) -> None:
        self._repo.mark_upload_failed(upload_id, error_code, org_id=org_id)

    def complete_upload(self, upload_id: str, org_id: str | None = None) -> dict[str, Any]:
        upload = self._repo.get_upload(upload_id, org_id=org_id)
        if upload is None:
            raise ServiceError(404, "UPLOAD_NOT_FOUND", f"Upload '{upload_id}' not found")
        with _map_repo_errors():
            upload.ensure_accepting_data(action="be completed")

        dest_path = resolve_s3_uri(upload.s3_archive_uri)
        if not dest_path.is_file():
            self._repo.mark_upload_failed(upload_id, "ARCHIVE_NOT_FOUND", org_id=org_id)
            raise ServiceError(400, "ARCHIVE_NOT_FOUND", "Uploaded archive was not found in local S3 storage")

        actual_sha256, actual_size = _compute_file_sha256(dest_path)
        if actual_sha256.lower() != upload.sha256.lower():
            self._repo.mark_upload_failed(upload_id, "CHECKSUM_MISMATCH", org_id=org_id)
            raise ServiceError(
                400,
                "CHECKSUM_MISMATCH",
                f"Expected sha256 {upload.sha256}, got {actual_sha256}",
            )

        with _map_repo_errors():
            asmt, completed_upload = self._repo.complete_upload(
                upload_id=upload_id,
                actual_size=actual_size,
                now_iso=utc_now_iso(),
            )

        return {
            "assessment_id": asmt.assessment_id,
            "upload_id": completed_upload.upload_id,
            "revision": completed_upload.revision,
            "status": completed_upload.status.value,
            "sha256": completed_upload.sha256,
            "compressed_size_bytes": actual_size,
            "s3_archive_uri": completed_upload.s3_archive_uri,
            "next_step": f"Call verify_assessment with assessment_id='{asmt.assessment_id}'.",
        }

    def enqueue_verification(self, assessment_id: str, base_url: str, org_id: str | None = None) -> dict[str, Any]:
        preview_url = f"{base_url}/assessments/{assessment_id}/preview"
        with _map_repo_errors():
            ver = self._repo.enqueue_verification(
                assessment_id=assessment_id,
                preview_url=preview_url,
                now_iso=utc_now_iso(),
                org_id=org_id,
            )

        return {
            "assessment_id": ver.assessment_id,
            "verification_id": ver.verification_id,
            "revision": ver.revision,
            "status": "verifying",
            "poll_interval_sec": 2,
        }

    def get_status_payload(self, assessment_id: str, base_url: str, org_id: str | None = None) -> dict[str, Any]:
        snapshot = self._repo.get_status_snapshot(assessment_id, org_id=org_id)
        if snapshot is None:
            raise ServiceError(404, "ASSESSMENT_NOT_FOUND", f"Assessment '{assessment_id}' not found")

        asmt, ver = snapshot
        effective_status = asmt.effective_status(ver)
        preview_url = (ver.preview_url if ver and ver.preview_url else None) or (
            f"{base_url}/assessments/{assessment_id}/preview"
        )
        return {
            "assessment_id": asmt.assessment_id,
            "title": asmt.title,
            "revision": asmt.current_revision,
            "status": effective_status,
            "verification_id": ver.verification_id if ver else None,
            "current_gate": ver.current_gate if ver else None,
            "checks": ver.checks if ver else None,
            "failed_gate": ver.failed_gate if ver else None,
            "error_code": ver.error_code if ver else None,
            "errors": ver.errors if ver else [],
            "logs_tail": ver.logs_tail if ver else None,
            "preview_url": preview_url,
            "dashboard_lock_url": f"{base_url}/assessments/{assessment_id}/preview",
            "locked_upload_id": asmt.locked_upload_id,
        }

    def lock_assessment(self, assessment_id: str, org_id: str | None = None) -> dict[str, Any]:
        with _map_repo_errors():
            locked = self._repo.lock_assessment(
                assessment_id,
                now_iso=utc_now_iso(),
                org_id=org_id,
            )

        return {
            "assessment_id": locked.assessment_id,
            "status": locked.status.value,
            "locked_upload_id": locked.locked_upload_id,
        }

    def ingest_dashboard_zip(
        self,
        *,
        archive_bytes: bytes,
        base_url: str,
        assessment_id: str | None = None,
        org_id: str = "org_local",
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
            org_id=org_id,
            created_by="web_user",
        )
        aid = init_res["assessment_id"]
        if init_res.get("status") == "no_changes_detected":
            if init_res.get("current_verification_status") in ("failed", "superseded"):
                self.enqueue_verification(aid, base_url, org_id=org_id)
            return aid

        self.store_upload_bytes(init_res["upload_id"], archive_bytes, org_id=org_id)
        self.complete_upload(init_res["upload_id"], org_id=org_id)
        self.enqueue_verification(aid, base_url, org_id=org_id)
        return aid

    def cleanup_expired_artifacts(self, retention_days: int = 14) -> dict[str, int]:
        """Delete unreferenced upload archives older than retention_days and archive stale drafts."""
        cutoff_iso = (
            (datetime.now(timezone.utc) - timedelta(days=retention_days))
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        purged_uploads, archived_assessments = self._repo.cleanup_expired_artifacts(
            cutoff_iso=cutoff_iso,
            now_iso=utc_now_iso(),
        )
        for upload in purged_uploads:
            try:
                archive_path = resolve_s3_uri(upload.s3_archive_uri)
                if archive_path.parent.is_dir():
                    shutil.rmtree(archive_path.parent, ignore_errors=True)
            except ValueError:
                pass

        return {
            "deleted_uploads": len(purged_uploads),
            "archived_assessments": archived_assessments,
        }
