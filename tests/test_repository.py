"""Unit tests for OpenRound domain models, protocols, and SQLiteAssessmentRepository."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from openround_core.models import (
    Assessment,
    AssessmentStatus,
    AssessmentUpload,
    EntityNotFoundError,
    InvalidStateError,
    UploadStatus,
    VerificationJob,
    VerificationStatus,
)
from openround_core.repository import (
    AssessmentRepository,
    SQLiteAssessmentRepository,
    VerificationQueueRepository,
)
from openround_core.store import get_conn, init_db
from runner.worker import process_next_job
from server.service import AssessmentService, ServiceError


class TestRepositoryPattern(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.storage_dir = self.tmp_path / "s3"
        self.db_path = self.storage_dir / "openround.db"
        init_db(db_path=self.db_path, storage_dir=self.storage_dir)
        self.repo = SQLiteAssessmentRepository(db_path=self.db_path, storage_dir=self.storage_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sqlite_repository_satisfies_both_segregated_protocols(self) -> None:
        self.assertIsInstance(self.repo, AssessmentRepository)
        self.assertIsInstance(self.repo, VerificationQueueRepository)

    def test_domain_entity_state_guards(self) -> None:
        locked = Assessment(
            assessment_id="asmt_1",
            org_id="org_local",
            created_by="user_local",
            title="Test",
            current_revision=1,
            status=AssessmentStatus.LOCKED_PUBLISHED,
            locked_upload_id="upl_1",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        with self.assertRaises(InvalidStateError) as ctx:
            locked.ensure_mutable()
        self.assertEqual(ctx.exception.code, "ASSESSMENT_LOCKED")

        upload = AssessmentUpload(
            upload_id="upl_1",
            assessment_id="asmt_1",
            revision=1,
            source_type="mcp",
            s3_archive_uri="local-s3://asmt_1/uploads/upl_1/archive.tar.gz",
            sha256="abc",
            size_bytes=10,
            files_count=1,
            status=UploadStatus.UPLOADED,
            error_code=None,
            created_at="2026-01-01T00:00:00Z",
        )
        with self.assertRaises(InvalidStateError) as ctx_upl:
            upload.ensure_accepting_data()
        self.assertEqual(ctx_upl.exception.code, "INVALID_UPLOAD_STATE")

        ver = VerificationJob(
            verification_id="ver_1",
            assessment_id="asmt_1",
            upload_id="upl_1",
            revision=1,
            status=VerificationStatus.QUEUED,
            current_gate="HYGIENE_GATE",
            failed_gate=None,
            error_code=None,
            checks=None,
        )
        self.assertEqual(ver.effective_status(), "verifying")

    def test_service_translates_repository_exceptions_and_isolates_db(self) -> None:
        svc = AssessmentService(repo=self.repo)
        with self.assertRaises(ServiceError) as ctx:
            svc.get_status_payload("asmt_missing", "http://127.0.0.1:8787")
        self.assertEqual(ctx.exception.http_status, 404)
        self.assertEqual(ctx.exception.code, "ASSESSMENT_NOT_FOUND")

        with self.assertRaises(EntityNotFoundError):
            self.repo.enqueue_verification(
                assessment_id="asmt_missing",
                preview_url="http://127.0.0.1:8787/assessments/asmt_missing/preview",
                now_iso="2026-01-01T00:00:00Z",
            )

    def test_worker_reaps_expired_lease_via_queue_repository(self) -> None:
        init_res = self.repo.init_upload(
            sha256="deadbeef" * 8,
            size_bytes=128,
            files_count=2,
            assessment_id=None,
            source_type="mcp",
            org_id="org_local",
            created_by="user_local",
            title="Lease Test",
            now_iso="2026-01-01T00:00:00Z",
        )
        assert init_res.upload_id is not None
        asmt, _ = self.repo.complete_upload(
            upload_id=init_res.upload_id,
            actual_size=128,
            now_iso="2026-01-01T00:00:05Z",
        )
        ver = self.repo.enqueue_verification(
            assessment_id=asmt.assessment_id,
            preview_url=f"http://127.0.0.1:8787/assessments/{asmt.assessment_id}/preview",
            now_iso="2026-01-01T00:00:10Z",
        )
        claim = self.repo.claim_next_job(
            worker_id="wrk_dead",
            now_iso="2026-01-01T00:00:15Z",
            lease_expires_at="2020-01-01T00:00:00Z",
        )
        self.assertIsNotNone(claim)
        assert claim is not None
        self.assertEqual(claim.job.verification_id, ver.verification_id)

        # Next poll through runner.worker should reap the expired lease cleanly
        next_id = process_next_job(
            storage_dir=self.storage_dir,
            db_path=self.db_path,
            repo=self.repo,
        )
        self.assertIsNone(next_id)

        snapshot = self.repo.get_status_snapshot(asmt.assessment_id)
        self.assertIsNotNone(snapshot)
        assert snapshot is not None
        updated_asmt, updated_ver = snapshot
        self.assertEqual(updated_asmt.status, AssessmentStatus.FAILED)
        self.assertIsNotNone(updated_ver)
        assert updated_ver is not None
        self.assertEqual(updated_ver.status, VerificationStatus.FAILED)
        self.assertEqual(updated_ver.error_code, "WORKER_LEASE_EXPIRED")

        # Verify zero queued jobs remain
        conn = get_conn(db_path=self.db_path, storage_dir=self.storage_dir)
        try:
            count = conn.execute("SELECT COUNT(*) FROM assessment_verifications WHERE status = 'queued'").fetchone()[0]
            self.assertEqual(count, 0)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
