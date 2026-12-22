"""End-to-end integration tests for OpenRound MCP -> Server -> S3 -> Runner."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mcp_server.packager import package_folder
from runner.worker import run_forever
from server.app import create_server


def _write_sample_assessment(folder: Path, *, setup_cmd: str = 'python -c "print(\'setup ok\')"') -> None:
    (folder / "app").mkdir(parents=True, exist_ok=True)
    (folder / "tests").mkdir(parents=True, exist_ok=True)
    (folder / ".git").mkdir(parents=True, exist_ok=True)
    (folder / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (folder / ".env").write_text("SECRET_KEY=supersecret\n", encoding="utf-8")
    (folder / "node_modules").mkdir(parents=True, exist_ok=True)
    (folder / "node_modules" / "junk.js").write_text("console.log('ignore');\n", encoding="utf-8")

    (folder / "app" / "__init__.py").write_text("", encoding="utf-8")
    (folder / "app" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b  # intentional starter bug\n",
        encoding="utf-8",
    )
    (folder / "tests" / "test_calc.py").write_text(
        "import unittest\nfrom app.calc import add\n\n"
        "class TestCalc(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    (folder / "README.md").write_text("# Fix Calculator\nFix `add` in `app/calc.py`.\n", encoding="utf-8")
    (folder / "evaluation.md").write_text("# Evaluator Rubric\nMust fix `add`.\n", encoding="utf-8")
    (folder / "openround.json").write_text(
        json.dumps(
            {
                "title": "Fix Broken Calculator Addition",
                "difficulty": "easy",
                "time_limit_minutes": 30,
                "tags": ["python", "unit-testing"],
                "docker": {"image": "python:3.11-slim"},
                "setup_command": setup_cmd,
                "run_command": "python -c \"import app.calc\"",
                "test_command": "python -m unittest -v tests/test_calc.py",
                "locked_test_files": ["tests/test_calc.py"],
                "expected_starter_outcome": "fail",
                "timeout_sec": 60,
            },
            indent=2,
        ),
        encoding="utf-8",
    )


class TestOpenRoundE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.storage_dir = self.tmp_path / "s3_store"
        self.db_path = self.storage_dir / "openround.db"

        self._orig_env = dict(os.environ)
        os.environ["OPENROUND_STORAGE_DIR"] = str(self.storage_dir)
        os.environ["OPENROUND_DB_PATH"] = str(self.db_path)
        os.environ["OPENROUND_RUNNER_MODE"] = "local"
        os.environ["OPENROUND_REQUIRE_AUTH"] = "false"

        self.httpd = create_server("127.0.0.1", 0)
        port = self.httpd.server_address[1]
        self.api_url = f"http://127.0.0.1:{port}"
        os.environ["OPENROUND_API_URL"] = self.api_url

        self.server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.server_thread.start()

        self.stop_worker = threading.Event()
        self.worker_thread = threading.Thread(
            target=run_forever,
            kwargs={
                "poll_interval": 0.1,
                "stop_event": self.stop_worker,
                "storage_dir": self.storage_dir,
                "db_path": self.db_path,
                "api_url": self.api_url,
            },
            daemon=True,
        )
        self.worker_thread.start()

    def tearDown(self) -> None:
        self.stop_worker.set()
        self.worker_thread.join(timeout=3)
        self.httpd.shutdown()
        self.httpd.server_close()
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._tmp.cleanup()

    def _call_mcp_session(self, requests_list: list[dict]) -> list[dict]:
        env = dict(os.environ)
        env["OPENROUND_API_URL"] = self.api_url
        env["OPENROUND_STORAGE_DIR"] = str(self.storage_dir)
        env["OPENROUND_DB_PATH"] = str(self.db_path)

        payload = "\n".join(json.dumps(r) for r in requests_list) + "\n"
        proc = subprocess.run(
            [sys.executable, "-u", str(REPO_ROOT / "mcp_server" / "server.py")],
            input=payload,
            text=True,
            capture_output=True,
            env=env,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, f"MCP stderr: {proc.stderr}")
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        return [json.loads(line) for line in lines]

    def test_example_assessment_packages_cleanly(self) -> None:
        result = package_folder(str(REPO_ROOT / "example_assessment"))
        self.assertGreaterEqual(result.files_count, 8)
        self.assertEqual(len(result.sha256), 64)

    def test_full_mcp_push_verify_dedup_fix_and_lock(self) -> None:
        asmt_dir = self.tmp_path / "calc_assessment"
        # Start with a broken setup command to exercise failure -> iterate -> verified
        _write_sample_assessment(asmt_dir, setup_cmd='python -c "import sys; sys.exit(1)"')

        # 1. Initialize, list tools, get spec, push rev 1, verify rev 1
        responses = self._call_mcp_session(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_assessment_spec", "arguments": {}}},
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "push_assessment_folder", "arguments": {"folder_path": str(asmt_dir)}},
                },
            ]
        )
        self.assertEqual(len(responses), 4)
        tool_names = [t["name"] for t in responses[1]["result"]["tools"]]
        self.assertEqual(
            tool_names,
            ["get_assessment_spec", "push_assessment_folder", "verify_assessment", "get_assessment_status"],
        )

        push_res = json.loads(responses[3]["result"]["content"][0]["text"])
        self.assertEqual(push_res["status"], "uploaded")
        self.assertEqual(push_res["revision"], 1)
        assessment_id = push_res["assessment_id"]
        self.assertIn(".git/", push_res["stripped_paths"])
        self.assertIn(".env", push_res["stripped_paths"])

        # 2. Trigger verify on rev 1 and poll until failed
        self._call_mcp_session(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "verify_assessment", "arguments": {"assessment_id": assessment_id}},
                }
            ]
        )
        status_payload = {}
        for _ in range(40):
            res = self._call_mcp_session(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {"name": "get_assessment_status", "arguments": {"assessment_id": assessment_id}},
                    }
                ]
            )
            status_payload = json.loads(res[0]["result"]["content"][0]["text"])
            if status_payload["status"] in ("verified", "failed"):
                break
            time.sleep(0.15)
        self.assertEqual(status_payload["status"], "failed")
        self.assertEqual(status_payload["failed_gate"], "SETUP_OR_DOCKER_GATE")

        # 3. Fix setup command locally, push rev 2, verify rev 2 -> verified
        _write_sample_assessment(asmt_dir, setup_cmd='python -c "print(\'setup ok\')"')
        rev2_res = self._call_mcp_session(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {
                        "name": "push_assessment_folder",
                        "arguments": {"folder_path": str(asmt_dir), "assessment_id": assessment_id},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {"name": "verify_assessment", "arguments": {"assessment_id": assessment_id}},
                },
            ]
        )
        push_rev2 = json.loads(rev2_res[0]["result"]["content"][0]["text"])
        self.assertEqual(push_rev2["revision"], 2)

        for _ in range(40):
            res = self._call_mcp_session(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 9,
                        "method": "tools/call",
                        "params": {"name": "get_assessment_status", "arguments": {"assessment_id": assessment_id}},
                    }
                ]
            )
            status_payload = json.loads(res[0]["result"]["content"][0]["text"])
            if status_payload["status"] in ("verified", "failed"):
                break
            time.sleep(0.15)

        self.assertEqual(status_payload["status"], "verified")
        self.assertTrue(status_payload["checks"]["test_execution_valid"])
        self.assertEqual(status_payload["checks"]["actual_starter_outcome"], "fail")

        # Check candidate bundle in .openround_s3 stripped evaluation.md
        upload_id_2 = push_rev2["upload_id"]
        candidate_bundle = self.storage_dir / assessment_id / "uploads" / upload_id_2 / "candidate_bundle.tar.gz"
        self.assertTrue(candidate_bundle.exists())
        with tarfile.open(candidate_bundle, "r:gz") as tf:
            names = tf.getnames()
            self.assertNotIn("evaluation.md", names)
            self.assertIn("README.md", names)
            self.assertIn("tests/test_calc.py", names)

        # 4. Push unchanged folder -> no_changes_detected
        noop_res = self._call_mcp_session(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "push_assessment_folder",
                        "arguments": {"folder_path": str(asmt_dir), "assessment_id": assessment_id},
                    },
                }
            ]
        )
        noop_payload = json.loads(noop_res[0]["result"]["content"][0]["text"])
        self.assertEqual(noop_payload["status"], "no_changes_detected")
        self.assertEqual(noop_payload["revision"], 2)

        # 5. Lock via REST dashboard endpoint -> locked_published, subsequent push blocked
        lock_req = urllib.request.Request(f"{self.api_url}/v1/assessments/{assessment_id}/lock", method="POST", data=b"{}")
        with urllib.request.urlopen(lock_req) as resp:
            lock_data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(lock_data["status"], "locked_published")

        locked_push = self._call_mcp_session(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "push_assessment_folder",
                        "arguments": {"folder_path": str(asmt_dir), "assessment_id": assessment_id},
                    },
                }
            ]
        )
        self.assertTrue(locked_push[0]["result"]["isError"])
        locked_err = json.loads(locked_push[0]["result"]["content"][0]["text"])
        self.assertEqual(locked_err["error"]["code"], "ASSESSMENT_LOCKED")

    def test_reference_solution_proves_solvability_and_strips_solution(self) -> None:
        asmt_dir = self.tmp_path / "calc_with_solution"
        _write_sample_assessment(asmt_dir)
        manifest = json.loads((asmt_dir / "openround.json").read_text(encoding="utf-8"))
        manifest["reference_solution_dir"] = "solution"
        (asmt_dir / "openround.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        # Start with a buggy reference solution -> verification must fail with REFERENCE_SOLUTION_FAILED
        (asmt_dir / "solution" / "app").mkdir(parents=True, exist_ok=True)
        (asmt_dir / "solution" / "app" / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )

        push1 = self._call_mcp_session(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "push_assessment_folder", "arguments": {"folder_path": str(asmt_dir)}},
                }
            ]
        )
        asmt_id = json.loads(push1[0]["result"]["content"][0]["text"])["assessment_id"]
        self._call_mcp_session(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "verify_assessment", "arguments": {"assessment_id": asmt_id}},
                }
            ]
        )

        status_payload = {}
        for _ in range(40):
            res = self._call_mcp_session(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "get_assessment_status", "arguments": {"assessment_id": asmt_id}},
                    }
                ]
            )
            status_payload = json.loads(res[0]["result"]["content"][0]["text"])
            if status_payload["status"] in ("verified", "failed"):
                break
            time.sleep(0.15)
        self.assertEqual(status_payload["status"], "failed")
        self.assertEqual(status_payload["error_code"], "REFERENCE_SOLUTION_FAILED")

        # Fix reference solution -> starter fails, reference passes, solution/ stripped from candidate_bundle
        (asmt_dir / "solution" / "app" / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        push2_res = self._call_mcp_session(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "push_assessment_folder",
                        "arguments": {"folder_path": str(asmt_dir), "assessment_id": asmt_id},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "verify_assessment", "arguments": {"assessment_id": asmt_id}},
                },
            ]
        )
        ref_upload_id = json.loads(push2_res[0]["result"]["content"][0]["text"])["upload_id"]

        for _ in range(40):
            res = self._call_mcp_session(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {"name": "get_assessment_status", "arguments": {"assessment_id": asmt_id}},
                    }
                ]
            )
            status_payload = json.loads(res[0]["result"]["content"][0]["text"])
            if status_payload["status"] in ("verified", "failed"):
                break
            time.sleep(0.15)

        self.assertEqual(status_payload["status"], "verified")
        self.assertTrue(status_payload["checks"]["reference_solution_checked"])
        self.assertTrue(status_payload["checks"]["reference_solution_passed"])
        self.assertIn("solution/", status_payload["checks"]["stripped_evaluator_files"])

        bundle = self.storage_dir / asmt_id / "uploads" / ref_upload_id / "candidate_bundle.tar.gz"
        with tarfile.open(bundle, "r:gz") as tf:
            names = tf.getnames()
            self.assertNotIn("evaluation.md", names)
            self.assertFalse(any(n == "solution" or n.startswith("solution/") for n in names))

    def test_mcp_instructions_and_shared_contract_hygiene(self) -> None:
        init_res = self._call_mcp_session(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_assessment_spec", "arguments": {}}},
            ]
        )
        self.assertIn("instructions", init_res[0]["result"])
        self.assertIn("difficulty", init_res[0]["result"]["instructions"])
        spec_payload = json.loads(init_res[1]["result"]["content"][0]["text"])
        self.assertIn("authoring_guidelines", spec_payload)
        self.assertIn("difficulty_calibration", spec_payload)

        # Verify harness error (No module named) is rejected as TEST_HARNESS_ERROR, not valid starter fail
        bad_harness = self.tmp_path / "bad_harness"
        _write_sample_assessment(bad_harness)
        m_bad = json.loads((bad_harness / "openround.json").read_text(encoding="utf-8"))
        m_bad["test_command"] = "python -m definitely_missing_test_runner_xyz"
        (bad_harness / "openround.json").write_text(json.dumps(m_bad, indent=2), encoding="utf-8")
        bad_pkg = package_folder(str(bad_harness))
        bad_arch = self.storage_dir / "bad_harness.tar.gz"
        bad_arch.parent.mkdir(parents=True, exist_ok=True)
        bad_arch.write_bytes(bad_pkg.archive_bytes)

        from runner.verifier import verify_archive
        bad_res = verify_archive(str(bad_arch), storage_dir=self.storage_dir, runner_mode="local")
        self.assertEqual(bad_res["status"], "failed")
        self.assertEqual(bad_res["error_code"], "TEST_HARNESS_ERROR")

        # Verify Gate 1 rejects secret keys uploaded directly via web_zip (bypassing MCP packager)
        import io
        import zipfile
        from runner.verifier import verify_archive

        zip_path = self.storage_dir / "direct_secret.zip"
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("id_rsa", "PRIVATE KEY")
            zf.writestr("README.md", "# Test")
            zf.writestr("evaluation.md", "# Eval")
        zip_path.write_bytes(buf.getvalue())

        res = verify_archive(str(zip_path), storage_dir=self.storage_dir, runner_mode="local")
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["error_code"], "FORBIDDEN_FILE_PRESENT")

    def test_ttl_cleanup_preserves_locked_and_purges_stale_drafts(self) -> None:
        from openround_core.store import get_conn
        from server.service import AssessmentService

        svc = AssessmentService()
        asmt_dir = self.tmp_path / "ttl_sample"
        _write_sample_assessment(asmt_dir)
        pkg = package_folder(str(asmt_dir))

        stale = svc.init_upload(
            sha256=pkg.sha256,
            size_bytes=pkg.compressed_size_bytes,
            files_count=pkg.files_count,
            base_url=self.api_url,
        )
        svc.store_upload_bytes(stale["upload_id"], pkg.archive_bytes)
        svc.complete_upload(stale["upload_id"])
        stale_folder = self.storage_dir / stale["assessment_id"] / "uploads" / stale["upload_id"]
        self.assertTrue(stale_folder.exists())

        conn = get_conn()
        try:
            old_ts = "2020-01-01T00:00:00Z"
            conn.execute("UPDATE assessment_uploads SET created_at = ? WHERE upload_id = ?", (old_ts, stale["upload_id"]))
            conn.execute("UPDATE assessments SET updated_at = ? WHERE assessment_id = ?", (old_ts, stale["assessment_id"]))
            conn.commit()
        finally:
            conn.close()

        summary = svc.cleanup_expired_artifacts(retention_days=14)
        self.assertEqual(summary["deleted_uploads"], 1)
        self.assertEqual(summary["archived_assessments"], 1)
        self.assertFalse(stale_folder.exists())
        status = svc.get_status_payload(stale["assessment_id"], self.api_url)
        self.assertEqual(status["status"], "archived")


if __name__ == "__main__":
    unittest.main(verbosity=2)
