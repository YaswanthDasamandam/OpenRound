"""Regression tests for security, contracts, repository, MCP, and runner fixes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mcp_server.client import OpenRoundClient
from mcp_server.packager import package_folder
from mcp_server.server import MCPServer
from openround_core.contracts import check_forbidden_archive_parts, validate_manifest_dict
from openround_core.models import AssessmentStatus
from openround_core.repository import SQLiteAssessmentRepository
from openround_core.store import get_conn, init_db
from runner.verifier import _DockerSandbox, _LocalSandbox
from server.app import create_server
from server.service import AssessmentService, ServiceError


class TestSecurityAndContracts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.storage_dir = self.tmp_path / "s3"
        self.db_path = self.storage_dir / "openround.db"
        self._orig_env = dict(os.environ)
        os.environ["OPENROUND_STORAGE_DIR"] = str(self.storage_dir)
        os.environ["OPENROUND_DB_PATH"] = str(self.db_path)
        init_db(db_path=self.db_path, storage_dir=self.storage_dir)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._tmp.cleanup()

    def test_contracts_normalization_and_image_validation(self) -> None:
        manifest = {
            "title": "Sample Assessment Title",
            "difficulty": "easy",
            "time_limit_minutes": 45,
            "tags": ["python"],
            "docker": {"dockerfile": r"docker\Dockerfile"},
            "setup_command": "echo ok",
            "test_command": "pytest",
            "locked_test_files": [r"tests\test_one.py", "tests/test_one.py"],
            "expected_starter_outcome": "fail",
            "timeout_sec": 60,
        }
        normalized, err_code, errors = validate_manifest_dict(manifest)
        self.assertIsNone(err_code, errors)
        assert normalized is not None
        self.assertEqual(normalized["docker"]["dockerfile"], "docker/Dockerfile")
        self.assertEqual(normalized["locked_test_files"], ["tests/test_one.py"])

        bad_img = dict(manifest, docker={"image": "--privileged python:3.11"})
        _, err_code, _ = validate_manifest_dict(bad_img)
        self.assertEqual(err_code, "INVALID_MANIFEST")

    def test_forbidden_parts_distinguishes_file_vs_dir(self) -> None:
        # Regular file named 'build' is allowed; directory named 'build' is rejected
        check_forbidden_archive_parts(["src", "build"], "src/build", is_dir=False)
        with self.assertRaises(PermissionError):
            check_forbidden_archive_parts(["build", "out.js"], "build/out.js", is_dir=False)
        with self.assertRaises(PermissionError):
            check_forbidden_archive_parts(["build"], "build/", is_dir=True)

    def test_upload_org_isolation_and_mark_failed_guard(self) -> None:
        repo = SQLiteAssessmentRepository(db_path=self.db_path, storage_dir=self.storage_dir)
        svc = AssessmentService(repo=repo)
        init = svc.init_upload(
            sha256="a" * 64,
            size_bytes=5,
            files_count=1,
            base_url="http://127.0.0.1:8787",
            org_id="org_alpha",
        )
        upload_id = init["upload_id"]

        # Another org cannot upload bytes to org_alpha's upload_id
        with self.assertRaises(ServiceError) as ctx:
            svc.store_upload_bytes(upload_id, b"hello", org_id="org_beta")
        self.assertEqual(ctx.exception.http_status, 404)

        # Another org cannot mark org_alpha's upload failed
        svc.mark_upload_failed(upload_id, "UPLOAD_FAILED", org_id="org_beta")
        self.assertEqual(repo.get_upload(upload_id).status.value, "uploading")

        # Complete upload then verify mark_upload_failed does not overwrite 'uploaded'
        svc.store_upload_bytes(upload_id, b"hello", org_id="org_alpha")
        import hashlib
        sha = hashlib.sha256(b"hello").hexdigest()
        init2 = svc.init_upload(
            sha256=sha,
            size_bytes=5,
            files_count=1,
            base_url="http://127.0.0.1:8787",
            org_id="org_alpha",
        )
        svc.store_upload_bytes(init2["upload_id"], b"hello", org_id="org_alpha")
        svc.complete_upload(init2["upload_id"], org_id="org_alpha")
        svc.mark_upload_failed(init2["upload_id"], "UPLOAD_FAILED", org_id="org_alpha")
        self.assertEqual(repo.get_upload(init2["upload_id"]).status.value, "uploaded")

    def test_cleanup_archives_verified_and_blocks_mutations(self) -> None:
        repo = SQLiteAssessmentRepository(db_path=self.db_path, storage_dir=self.storage_dir)
        svc = AssessmentService(repo=repo)
        init = svc.init_upload(
            sha256="b" * 64,
            size_bytes=5,
            files_count=1,
            base_url="http://127.0.0.1:8787",
        )
        aid = init["assessment_id"]
        uid = init["upload_id"]
        conn = get_conn(db_path=self.db_path, storage_dir=self.storage_dir)
        try:
            old_ts = "2020-01-01T00:00:00Z"
            conn.execute("UPDATE assessments SET status = 'verified', updated_at = ? WHERE assessment_id = ?", (old_ts, aid))
            conn.execute("UPDATE assessment_uploads SET status = 'uploaded', created_at = ? WHERE upload_id = ?", (old_ts, uid))
            conn.commit()
        finally:
            conn.close()

        summary = svc.cleanup_expired_artifacts(retention_days=14)
        self.assertEqual(summary["deleted_uploads"], 1)
        self.assertEqual(summary["archived_assessments"], 1)
        snap = repo.get_status_snapshot(aid)
        assert snap is not None
        self.assertEqual(snap[0].status, AssessmentStatus.ARCHIVED)

        with self.assertRaises(ServiceError) as ctx:
            svc.init_upload(sha256="c" * 64, size_bytes=1, files_count=1, base_url="http://127.0.0.1:8787", assessment_id=aid)
        self.assertEqual(ctx.exception.code, "ASSESSMENT_ARCHIVED")

    def test_http_put_requires_content_length_and_sanitizes_host(self) -> None:
        os.environ["OPENROUND_REQUIRE_AUTH"] = "false"
        httpd = create_server("127.0.0.1", 0)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            # Spoofed Host header with path/injection should be ignored in preview_url
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/assessments/uploads/init",
                method="POST",
                data=json.dumps({"sha256": "d" * 64, "size_bytes": 4, "files_count": 1}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Host": "evil.com/phish"},
            )
            with urllib.request.urlopen(req) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body["upload_url"].startswith(f"http://127.0.0.1:{port}/"))

            # PUT without Content-Length fails with 411
            import http.client
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.putrequest("PUT", f"/v1/storage/upload/{body['upload_id']}")
            conn.endheaders()
            put_resp = conn.getresponse()
            self.assertEqual(put_resp.status, 411)
            conn.close()
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_mcp_error_codes_and_package_title(self) -> None:
        server = MCPServer(client=OpenRoundClient(base_url="http://127.0.0.1:1"))
        res_non_str = server._dispatch_tool("verify_assessment", {"assessment_id": 123})
        self.assertEqual(res_non_str["error"]["code"], "INVALID_PARAMS")
        res_client = server.client.get_assessment_status("")
        self.assertEqual(res_client["error"]["code"], "INVALID_PARAMS")

        pkg = package_folder(str(REPO_ROOT / "example_assessment"))
        self.assertEqual(pkg.title, "Idempotent Payment Processing API")

    def test_docker_lock_files_fails_closed_and_local_sandbox_strips_token(self) -> None:
        os.environ["OPENROUND_API_TOKEN"] = "super-secret-token"
        local = _LocalSandbox()
        self.assertNotIn("OPENROUND_API_TOKEN", local._env)

        sandbox = _DockerSandbox("asmt_1", 1)
        exec_dir = self.tmp_path / "ws"
        (exec_dir / "tests").mkdir(parents=True)
        (exec_dir / "tests" / "test_a.py").write_text("assert True\n", encoding="utf-8")

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if "network" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "disconnect failed")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch("runner.verifier.subprocess.run", side_effect=fake_run):
            err_code, err_msg, _ = sandbox.lock_files(exec_dir, ["tests/test_a.py"])
        self.assertEqual(err_code, "DOCKER_NETWORK_ISOLATION_FAILED")
        self.assertIn("disconnect", err_msg or "")
        # Verify sticky bit (1777) and '--' were used
        self.assertTrue(any("1777" in c and "/workspace/tests" in c for c in calls))
        self.assertTrue(any("--" in c and "tests/test_a.py" in c for c in calls))


if __name__ == "__main__":
    unittest.main(verbosity=2)
