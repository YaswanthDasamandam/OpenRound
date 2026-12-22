"""Domain models, lifecycle enums, and exceptions for OpenRound assessments."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class AssessmentStatus(StrEnum):
    """Lifecycle states of an assessment aggregate."""

    DRAFT = "draft"
    VERIFYING = "verifying"
    VERIFIED = "verified"
    FAILED = "failed"
    LOCKED_PUBLISHED = "locked_published"
    ARCHIVED = "archived"


class UploadStatus(StrEnum):
    """Lifecycle states of a revision upload."""

    UPLOADING = "uploading"
    UPLOADED = "uploaded"
    UPLOAD_FAILED = "upload_failed"


class VerificationStatus(StrEnum):
    """Lifecycle states of a verification job."""

    QUEUED = "queued"
    VERIFYING = "verifying"
    VERIFIED = "verified"
    FAILED = "failed"
    SUPERSEDED = "superseded"


class RepositoryError(Exception):
    """Base error raised by the persistence or domain layer."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class EntityNotFoundError(RepositoryError):
    """Raised when an assessment or upload record does not exist."""


class InvalidStateError(RepositoryError):
    """Raised when an entity cannot execute a requested lifecycle transition."""


@dataclass(slots=True)
class AssessmentUpload:
    """Recorded archive upload belonging to an assessment revision."""

    upload_id: str
    assessment_id: str
    revision: int
    source_type: str
    s3_archive_uri: str
    sha256: str
    size_bytes: int
    files_count: int
    status: UploadStatus
    error_code: str | None
    created_at: str

    def ensure_accepting_data(self, *, action: str = "accept data") -> None:
        """Raise InvalidStateError unless the upload is currently in 'uploading' state."""
        if self.status != UploadStatus.UPLOADING:
            raise InvalidStateError(
                "INVALID_UPLOAD_STATE",
                f"Upload '{self.upload_id}' has status '{self.status.value}' and cannot {action}",
            )


@dataclass(slots=True)
class VerificationJob:
    """Recorded verification run for an assessment upload."""

    verification_id: str
    assessment_id: str
    upload_id: str
    revision: int
    status: VerificationStatus
    current_gate: str | None
    failed_gate: str | None
    error_code: str | None
    checks: dict[str, Any] | None
    errors: list[str] = field(default_factory=list)
    logs_tail: str | None = None
    preview_url: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    worker_id: str | None = None
    lease_expires_at: str | None = None

    def is_active(self) -> bool:
        """Return True while the verification job is queued or running."""
        return self.status in (VerificationStatus.QUEUED, VerificationStatus.VERIFYING)

    def effective_status(self) -> str:
        """Collapse internal 'queued' into public 'verifying' status."""
        if self.is_active():
            return VerificationStatus.VERIFYING.value
        return self.status.value


@dataclass(slots=True)
class Assessment:
    """Aggregate root representing an OpenRound assessment and its active lifecycle state."""

    assessment_id: str
    org_id: str
    created_by: str
    title: str | None
    current_revision: int
    status: AssessmentStatus
    locked_upload_id: str | None
    created_at: str
    updated_at: str

    def ensure_mutable(self, *, reason: str = "is locked_published and immutable") -> None:
        """Raise InvalidStateError when the assessment is locked or archived."""
        if self.status == AssessmentStatus.LOCKED_PUBLISHED:
            raise InvalidStateError(
                "ASSESSMENT_LOCKED",
                f"Assessment '{self.assessment_id}' {reason}",
            )
        if self.status == AssessmentStatus.ARCHIVED:
            raise InvalidStateError(
                "ASSESSMENT_ARCHIVED",
                f"Assessment '{self.assessment_id}' is archived and immutable",
            )

    def can_lock(self, latest_verification: VerificationJob | None) -> bool:
        """Return True if the aggregate or its current revision verification is verified."""
        if self.status == AssessmentStatus.VERIFIED:
            return True
        return (
            latest_verification is not None
            and latest_verification.revision == self.current_revision
            and latest_verification.status == VerificationStatus.VERIFIED
        )

    def effective_status(self, latest_verification: VerificationJob | None) -> str:
        """Compute the public assessment status from aggregate + latest matching verification."""
        if self.status == AssessmentStatus.LOCKED_PUBLISHED:
            return AssessmentStatus.LOCKED_PUBLISHED.value
        if latest_verification is not None and latest_verification.revision == self.current_revision:
            return latest_verification.effective_status()
        return self.status.value

    def to_summary_dict(self) -> dict[str, Any]:
        """Serialize summary columns for API and dashboard views."""
        return {
            "assessment_id": self.assessment_id,
            "org_id": self.org_id,
            "created_by": self.created_by,
            "title": self.title,
            "current_revision": self.current_revision,
            "status": self.status.value,
            "locked_upload_id": self.locked_upload_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(slots=True)
class UploadInitResult:
    """Outcome of initiating a revision upload (new upload slot or deduplicated no-op)."""

    assessment_id: str
    revision: int
    deduplicated: bool
    sha256: str
    upload_id: str | None = None
    s3_archive_uri: str | None = None
    current_verification_status: str | None = None


@dataclass(slots=True)
class VerificationJobClaim:
    """Verification job paired with its target upload claimed by a runner worker."""

    job: VerificationJob
    upload: AssessmentUpload | None
