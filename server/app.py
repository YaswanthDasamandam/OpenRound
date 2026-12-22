"""OpenRound Control Plane HTTP API, local S3 storage endpoint, and HTML dashboard."""

from __future__ import annotations

import hashlib
import html
import json
import os
import secrets
import sys
import tempfile
import threading
import uuid
import zipfile
from email.parser import BytesParser
from email.policy import default as email_default_policy
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "server"

from .db import get_conn, init_db, resolve_s3_uri, utc_now_iso
from .spec_data import LIMITS, get_spec_payload

MAX_COMPRESSED_BYTES = LIMITS["max_compressed_size_bytes"]
MAX_FILES_COUNT = LIMITS["max_files"]


class OpenRoundHTTPServer(ThreadingHTTPServer):
    """Multi-threaded HTTP server with address reuse and daemon worker threads."""

    allow_reuse_address = True
    daemon_threads = True


def _json_dumps(data: Any) -> bytes:
    return json.dumps(data, indent=2).encode("utf-8")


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
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _count_zip_files(data: bytes) -> int:
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)
    try:
        with zipfile.ZipFile(tmp_path, "r") as zf:
            return sum(1 for info in zf.infolist() if not info.is_dir())
    finally:
        tmp_path.unlink(missing_ok=True)


def _status_badge_style(status: str) -> str:
    colors = {
        "draft": ("#e2e8f0", "#334155"),
        "verifying": ("#fef3c7", "#92400e"),
        "queued": ("#fef3c7", "#92400e"),
        "verified": ("#dcfce7", "#166534"),
        "failed": ("#fee2e2", "#991b1b"),
        "locked_published": ("#dbeafe", "#1e40af"),
        "superseded": ("#f1f5f9", "#64748b"),
    }
    bg, fg = colors.get(status, ("#f1f5f9", "#334155"))
    return (
        f"display:inline-block;padding:3px 10px;border-radius:999px;"
        f"font-size:12px;font-weight:600;background:{bg};color:{fg};"
    )


def _render_layout(title: str, body: str) -> bytes:
    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(title)} — OpenRound</title>
  <style>
    :root {{ color-scheme: light; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      margin: 0; background: #f8fafc; color: #0f172a; line-height: 1.5;
    }}
    header {{
      background: #0f172a; color: #f8fafc; padding: 14px 24px;
      display: flex; align-items: center; justify-content: space-between;
    }}
    header a {{ color: #f8fafc; text-decoration: none; font-weight: 700; font-size: 18px; }}
    main {{ max-width: 980px; margin: 28px auto; padding: 0 20px 48px; }}
    .card {{
      background: #ffffff; border: 1px solid #e2e8f0; border-radius: 10px;
      padding: 20px; margin-bottom: 20px; box-shadow: 0 1px 2px rgba(15,23,42,0.04);
    }}
    h1, h2, h3 {{ margin-top: 0; }}
    table {{ width: 100%; border-collapse: collapse; }}
    th, td {{ text-align: left; padding: 10px 12px; border-bottom: 1px solid #e2e8f0; font-size: 14px; }}
    th {{ color: #475569; font-weight: 600; background: #f8fafc; }}
    .btn {{
      display: inline-block; padding: 8px 16px; border-radius: 7px; border: none;
      background: #2563eb; color: #fff; font-weight: 600; font-size: 14px; cursor: pointer;
      text-decoration: none;
    }}
    .btn:hover {{ background: #1d4ed8; }}
    .btn-lock {{ background: #16a34a; }}
    .btn-lock:hover {{ background: #15803d; }}
    .btn-secondary {{ background: #475569; }}
    input[type="text"], input[type="file"] {{
      padding: 8px 10px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 14px;
    }}
    pre {{
      background: #0f172a; color: #e2e8f0; padding: 14px; border-radius: 8px;
      overflow-x: auto; font-size: 13px; white-space: pre-wrap;
    }}
    .muted {{ color: #64748b; font-size: 13px; }}
    .row {{ display: flex; gap: 12px; flex-wrap: wrap; align-items: center; }}
    .error-box {{ background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; padding: 12px; border-radius: 8px; }}
  </style>
</head>
<body>
  <header>
    <a href="/">OpenRound Control Plane</a>
    <span class="muted" style="color:#94a3b8;">Local Assessment Dashboard</span>
  </header>
  <main>{body}</main>
</body>
</html>"""
    return doc.encode("utf-8")


class OpenRoundHandler(BaseHTTPRequestHandler):
    """HTTP request handler for OpenRound REST API, storage PUT, and Web Dashboard."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep default stderr logging concise; silence only if OPENROUND_QUIET=1.
        if os.environ.get("OPENROUND_QUIET") == "1":
            return
        super().log_message(format, *args)

    def _base_url(self) -> str:
        host = self.headers.get("Host")
        if not host:
            addr, port = self.server.server_address[:2]
            host = f"{addr}:{port}"
        return f"http://{host}"

    def _send_json(self, status_code: int, payload: Any) -> None:
        raw = _json_dumps(payload)
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_error_json(self, status_code: int, code: str, message: str) -> None:
        self._send_json(status_code, {"error": {"code": code, "message": message}})

    def _send_html(self, status_code: int, html_bytes: bytes) -> None:
        self.send_response(status_code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html_bytes)))
        self.end_headers()
        self.wfile.write(html_bytes)

    def _redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_exact_body(self, limit: int | None = None) -> tuple[bytes | None, str | None]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return None, "Missing Content-Length header"
        try:
            content_length = int(raw_len)
        except ValueError:
            return None, "Invalid Content-Length header"
        if content_length < 0:
            return None, "Negative Content-Length header"
        if limit is not None and content_length > limit:
            return None, "SIZE_LIMIT_EXCEEDED"

        chunks: list[bytes] = []
        remaining = content_length
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                return None, "INCOMPLETE_BODY"
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks), None

    def _read_json_body(self) -> tuple[dict[str, Any] | None, bool]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len == "0":
            return {}, True
        data, err = self._read_exact_body(limit=10 * 1024 * 1024)
        if err or data is None:
            self._send_error_json(400, "INVALID_REQUEST", err or "Unable to read request body")
            return None, False
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_error_json(400, "INVALID_JSON", f"Malformed JSON payload: {exc}")
            return None, False
        if not isinstance(parsed, dict):
            self._send_error_json(400, "INVALID_JSON", "JSON body must be an object")
            return None, False
        return parsed, True

    def _check_auth(self, path: str) -> bool:
        if not path.startswith("/v1/assessments"):
            return True
        if os.environ.get("OPENROUND_REQUIRE_AUTH", "false").lower() != "true":
            return True
        expected = os.environ.get("OPENROUND_API_TOKEN", "")
        if not expected:
            return True
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[len("Bearer ") :].strip()
            if secrets.compare_digest(token, expected):
                return True
        self._send_error_json(401, "UNAUTHORIZED", "Invalid or missing Bearer token")
        return False

    # ------------------------------------------------------------------
    # Route dispatchers
    # ------------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if not self._check_auth(path):
            return
        try:
            if path == "/health":
                self._send_json(200, {"status": "ok"})
            elif path == "/v1/assessments/spec":
                self._send_json(200, get_spec_payload())
            elif path == "/v1/assessments":
                self._handle_list_assessments()
            elif path.startswith("/v1/assessments/") and path.endswith("/status"):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[0] == "v1" and parts[1] == "assessments" and parts[3] == "status":
                    self._handle_get_status(unquote(parts[2]))
                else:
                    self._send_error_json(404, "NOT_FOUND", "Endpoint not found")
            elif path == "/":
                self._handle_dashboard()
            elif path.startswith("/assessments/") and path.endswith("/preview"):
                parts = path.strip("/").split("/")
                if len(parts) == 3 and parts[0] == "assessments" and parts[2] == "preview":
                    self._handle_preview_page(unquote(parts[1]))
                else:
                    self._send_html(404, _render_layout("Not Found", "<h1>404 Not Found</h1>"))
            else:
                if path.startswith("/v1/"):
                    self._send_error_json(404, "NOT_FOUND", "Endpoint not found")
                else:
                    self._send_html(404, _render_layout("Not Found", "<h1>404 Not Found</h1>"))
        except Exception as exc:  # pragma: no cover - defensive boundary
            self._send_error_json(500, "INTERNAL_ERROR", str(exc))

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if not self._check_auth(path):
            return
        try:
            if path == "/v1/assessments/uploads/init":
                self._handle_upload_init()
            elif path.startswith("/v1/assessments/uploads/") and path.endswith("/complete"):
                parts = path.strip("/").split("/")
                if len(parts) == 5 and parts[2] == "uploads" and parts[4] == "complete":
                    self._handle_upload_complete(unquote(parts[3]))
                else:
                    self._send_error_json(404, "NOT_FOUND", "Endpoint not found")
            elif path.startswith("/v1/assessments/") and path.endswith("/verify"):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[1] == "assessments" and parts[3] == "verify":
                    self._handle_verify(unquote(parts[2]))
                else:
                    self._send_error_json(404, "NOT_FOUND", "Endpoint not found")
            elif path.startswith("/v1/assessments/") and path.endswith("/lock"):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[1] == "assessments" and parts[3] == "lock":
                    self._handle_lock(unquote(parts[2]))
                else:
                    self._send_error_json(404, "NOT_FOUND", "Endpoint not found")
            elif path == "/dashboard/upload-zip":
                self._handle_dashboard_zip_upload()
            elif path.startswith("/dashboard/assessments/") and path.endswith("/lock"):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[1] == "assessments" and parts[3] == "lock":
                    self._handle_dashboard_lock(unquote(parts[2]))
                else:
                    self._send_html(404, _render_layout("Not Found", "<h1>404 Not Found</h1>"))
            else:
                self._send_error_json(404, "NOT_FOUND", "Endpoint not found")
        except Exception as exc:  # pragma: no cover - defensive boundary
            self._send_error_json(500, "INTERNAL_ERROR", str(exc))

    def do_PUT(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        try:
            if path.startswith("/v1/storage/upload/"):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[0] == "v1" and parts[1] == "storage" and parts[2] == "upload":
                    self._handle_storage_put(unquote(parts[3]))
                    return
            self._send_error_json(404, "NOT_FOUND", "Endpoint not found")
        except Exception as exc:  # pragma: no cover - defensive boundary
            self._send_error_json(500, "INTERNAL_ERROR", str(exc))

    # ------------------------------------------------------------------
    # REST API handlers
    # ------------------------------------------------------------------

    def _handle_list_assessments(self) -> None:
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT assessment_id, org_id, created_by, title, current_revision, "
                "status, locked_upload_id, created_at, updated_at "
                "FROM assessments ORDER BY updated_at DESC, created_at DESC"
            ).fetchall()
            self._send_json(200, {"assessments": [dict(r) for r in rows]})
        finally:
            conn.close()

    def _handle_upload_init(self) -> None:
        body, ok = self._read_json_body()
        if not ok or body is None:
            return

        sha256 = body.get("sha256")
        size_bytes = body.get("size_bytes")
        files_count = body.get("files_count")
        assessment_id = body.get("assessment_id")
        source_type = body.get("source_type") or "mcp"

        if not isinstance(sha256, str) or not sha256.strip():
            self._send_error_json(400, "INVALID_REQUEST", "sha256 must be a non-empty string")
            return
        sha256 = sha256.strip().lower()

        if not isinstance(size_bytes, int) or isinstance(size_bytes, bool) or size_bytes < 0:
            self._send_error_json(400, "INVALID_REQUEST", "size_bytes must be a non-negative integer")
            return
        if not isinstance(files_count, int) or isinstance(files_count, bool) or files_count < 0:
            self._send_error_json(400, "INVALID_REQUEST", "files_count must be a non-negative integer")
            return
        if source_type not in ("mcp", "web_zip"):
            self._send_error_json(400, "INVALID_REQUEST", "source_type must be 'mcp' or 'web_zip'")
            return

        if size_bytes > MAX_COMPRESSED_BYTES:
            self._send_error_json(
                400,
                "SIZE_LIMIT_EXCEEDED",
                f"Compressed archive size {size_bytes} exceeds limit of {MAX_COMPRESSED_BYTES} bytes",
            )
            return
        if files_count > MAX_FILES_COUNT:
            self._send_error_json(
                400,
                "FILE_COUNT_EXCEEDED",
                f"File count {files_count} exceeds limit of {MAX_FILES_COUNT}",
            )
            return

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
                if asmt is None:
                    self._send_error_json(
                        404, "ASSESSMENT_NOT_FOUND", f"Assessment '{assessment_id}' not found"
                    )
                    return
                if asmt["status"] == "locked_published":
                    self._send_error_json(
                        409,
                        "ASSESSMENT_LOCKED",
                        f"Assessment '{assessment_id}' is locked_published and immutable",
                    )
                    return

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
                    ver_status = (
                        latest_ver["status"] if latest_ver else asmt["status"]
                    )
                    if ver_status == "queued":
                        ver_status = "verifying"
                    self._send_json(
                        200,
                        {
                            "assessment_id": assessment_id,
                            "revision": current_revision,
                            "status": "no_changes_detected",
                            "sha256": sha256,
                            "current_verification_status": ver_status,
                        },
                    )
                    return
            else:
                assessment_id = f"asmt_{uuid.uuid4().hex[:8]}"

            next_rev = current_revision + 1
            upload_id = f"upl_{uuid.uuid4().hex[:8]}"
            ext = "zip" if source_type == "web_zip" else "tar.gz"
            s3_archive_uri = f"local-s3://{assessment_id}/rev_{next_rev}/archive.{ext}"

            if is_new:
                conn.execute(
                    "INSERT INTO assessments "
                    "(assessment_id, org_id, created_by, title, current_revision, status, locked_upload_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        assessment_id,
                        str(body.get("org_id") or "org_local"),
                        str(body.get("created_by") or "user_local"),
                        body.get("title"),
                        0,
                        "draft",
                        None,
                        now,
                        now,
                    ),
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

            upload_url = f"{self._base_url()}/v1/storage/upload/{upload_id}"
            self._send_json(
                200,
                {
                    "assessment_id": assessment_id,
                    "upload_id": upload_id,
                    "revision": next_rev,
                    "status": "uploading",
                    "upload_url": upload_url,
                    "s3_archive_uri": s3_archive_uri,
                },
            )
        finally:
            conn.close()

    def _handle_storage_put(self, upload_id: str) -> None:
        conn = get_conn()
        try:
            upload = conn.execute(
                "SELECT * FROM assessment_uploads WHERE upload_id = ?",
                (upload_id,),
            ).fetchone()
            if upload is None:
                self._send_error_json(404, "UPLOAD_NOT_FOUND", f"Upload '{upload_id}' not found")
                return
            if upload["status"] not in ("uploading",):
                self._send_error_json(
                    409,
                    "INVALID_UPLOAD_STATE",
                    f"Upload '{upload_id}' has status '{upload['status']}' and cannot accept data",
                )
                return

            data, err = self._read_exact_body(limit=MAX_COMPRESSED_BYTES)
            if err == "SIZE_LIMIT_EXCEEDED":
                conn.execute(
                    "UPDATE assessment_uploads SET status = 'upload_failed', error_code = 'SIZE_LIMIT_EXCEEDED' "
                    "WHERE upload_id = ?",
                    (upload_id,),
                )
                conn.commit()
                self._send_error_json(
                    413,
                    "SIZE_LIMIT_EXCEEDED",
                    f"Archive exceeds maximum allowed size of {MAX_COMPRESSED_BYTES} bytes",
                )
                return
            if err or data is None:
                conn.execute(
                    "UPDATE assessment_uploads SET status = 'upload_failed', error_code = 'UPLOAD_FAILED' "
                    "WHERE upload_id = ?",
                    (upload_id,),
                )
                conn.commit()
                self._send_error_json(400, "UPLOAD_FAILED", err or "Failed to read upload body")
                return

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

            self._send_json(200, {"upload_id": upload_id, "bytes_written": len(data)})
        finally:
            conn.close()

    def _handle_upload_complete(self, upload_id: str) -> None:
        conn = get_conn()
        try:
            upload = conn.execute(
                "SELECT * FROM assessment_uploads WHERE upload_id = ?",
                (upload_id,),
            ).fetchone()
            if upload is None:
                self._send_error_json(404, "UPLOAD_NOT_FOUND", f"Upload '{upload_id}' not found")
                return

            dest_path = resolve_s3_uri(upload["s3_archive_uri"])
            if not dest_path.is_file():
                conn.execute(
                    "UPDATE assessment_uploads SET status = 'upload_failed', error_code = 'ARCHIVE_NOT_FOUND' "
                    "WHERE upload_id = ?",
                    (upload_id,),
                )
                conn.commit()
                self._send_error_json(
                    400, "ARCHIVE_NOT_FOUND", "Uploaded archive was not found in local S3 storage"
                )
                return

            actual_sha256, actual_size = _compute_file_sha256(dest_path)
            if actual_sha256.lower() != upload["sha256"].lower():
                conn.execute(
                    "UPDATE assessment_uploads SET status = 'upload_failed', error_code = 'CHECKSUM_MISMATCH' "
                    "WHERE upload_id = ?",
                    (upload_id,),
                )
                conn.commit()
                self._send_error_json(
                    400,
                    "CHECKSUM_MISMATCH",
                    f"Expected sha256 {upload['sha256']}, got {actual_sha256}",
                )
                return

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

            self._send_json(
                200,
                {
                    "assessment_id": assessment_id,
                    "upload_id": upload_id,
                    "revision": revision,
                    "status": "uploaded",
                    "sha256": upload["sha256"],
                    "s3_archive_uri": upload["s3_archive_uri"],
                },
            )
        finally:
            conn.close()

    def _handle_verify(self, assessment_id: str) -> None:
        conn = get_conn()
        try:
            asmt = conn.execute(
                "SELECT * FROM assessments WHERE assessment_id = ?",
                (assessment_id,),
            ).fetchone()
            if asmt is None:
                self._send_error_json(
                    404, "ASSESSMENT_NOT_FOUND", f"Assessment '{assessment_id}' not found"
                )
                return
            if asmt["status"] == "locked_published":
                self._send_error_json(
                    409,
                    "ASSESSMENT_LOCKED",
                    f"Assessment '{assessment_id}' is locked_published",
                )
                return

            revision = int(asmt["current_revision"])
            upload = conn.execute(
                "SELECT * FROM assessment_uploads "
                "WHERE assessment_id = ? AND revision = ? AND status = 'uploaded' "
                "ORDER BY created_at DESC LIMIT 1",
                (assessment_id, revision),
            ).fetchone()
            if upload is None:
                self._send_error_json(
                    409,
                    "NO_UPLOADED_REVISION",
                    f"Assessment '{assessment_id}' has no uploaded archive for revision {revision}",
                )
                return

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
                    f"{self._base_url()}/assessments/{assessment_id}/preview",
                    None,
                    None,
                ),
            )
            conn.execute(
                "UPDATE assessments SET status = 'verifying', updated_at = ? WHERE assessment_id = ?",
                (now, assessment_id),
            )
            conn.commit()

            self._send_json(
                202,
                {
                    "assessment_id": assessment_id,
                    "verification_id": verification_id,
                    "revision": revision,
                    "status": "verifying",
                    "poll_interval_sec": 2,
                },
            )
        finally:
            conn.close()

    def _build_status_payload(self, conn: Any, assessment_id: str) -> dict[str, Any] | None:
        asmt = conn.execute(
            "SELECT * FROM assessments WHERE assessment_id = ?",
            (assessment_id,),
        ).fetchone()
        if asmt is None:
            return None

        revision = int(asmt["current_revision"])
        ver = conn.execute(
            "SELECT * FROM assessment_verifications "
            "WHERE assessment_id = ? AND revision = ? "
            "ORDER BY rowid DESC LIMIT 1",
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

        base_url = self._base_url()
        preview_url = (ver["preview_url"] if ver and ver["preview_url"] else None) or (
            f"{base_url}/assessments/{assessment_id}/preview"
        )
        dashboard_lock_url = f"{base_url}/assessments/{assessment_id}/preview"

        return {
            "assessment_id": assessment_id,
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
            "dashboard_lock_url": dashboard_lock_url,
        }

    def _handle_get_status(self, assessment_id: str) -> None:
        conn = get_conn()
        try:
            payload = self._build_status_payload(conn, assessment_id)
            if payload is None:
                self._send_error_json(
                    404, "ASSESSMENT_NOT_FOUND", f"Assessment '{assessment_id}' not found"
                )
                return
            self._send_json(200, payload)
        finally:
            conn.close()

    def _perform_lock(self, assessment_id: str) -> tuple[int, dict[str, Any]]:
        conn = get_conn()
        try:
            asmt = conn.execute(
                "SELECT * FROM assessments WHERE assessment_id = ?",
                (assessment_id,),
            ).fetchone()
            if asmt is None:
                return 404, {"error": {"code": "ASSESSMENT_NOT_FOUND", "message": f"Assessment '{assessment_id}' not found"}}
            if asmt["status"] == "locked_published":
                return 409, {"error": {"code": "ASSESSMENT_LOCKED", "message": f"Assessment '{assessment_id}' is already locked"}}

            revision = int(asmt["current_revision"])
            ver = conn.execute(
                "SELECT * FROM assessment_verifications "
                "WHERE assessment_id = ? AND revision = ? "
                "ORDER BY rowid DESC LIMIT 1",
                (assessment_id, revision),
            ).fetchone()

            is_verified = asmt["status"] == "verified" or (ver is not None and ver["status"] == "verified")
            if not is_verified:
                return 409, {
                    "error": {
                        "code": "ASSESSMENT_NOT_VERIFIED",
                        "message": f"Assessment '{assessment_id}' must have status 'verified' before locking",
                    }
                }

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
            return 200, {
                "assessment_id": assessment_id,
                "status": "locked_published",
                "locked_upload_id": locked_upload_id,
            }
        finally:
            conn.close()

    def _handle_lock(self, assessment_id: str) -> None:
        code, payload = self._perform_lock(assessment_id)
        self._send_json(code, payload)

    # ------------------------------------------------------------------
    # HTML Dashboard & Preview pages
    # ------------------------------------------------------------------

    def _handle_dashboard(self) -> None:
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT * FROM assessments ORDER BY updated_at DESC, created_at DESC"
            ).fetchall()
        finally:
            conn.close()

        table_rows = []
        for r in rows:
            aid = html.escape(r["assessment_id"])
            title = html.escape(r["title"] or "Untitled Assessment")
            status = r["status"]
            rev = int(r["current_revision"])
            updated = html.escape(r["updated_at"])
            badge = f'<span style="{_status_badge_style(status)}">{html.escape(status)}</span>'
            table_rows.append(
                f"<tr>"
                f"<td><a href='/assessments/{aid}/preview'><code>{aid}</code></a></td>"
                f"<td>{title}</td>"
                f"<td>rev {rev}</td>"
                f"<td>{badge}</td>"
                f"<td class='muted'>{updated}</td>"
                f"<td><a class='btn' href='/assessments/{aid}/preview'>Open</a></td>"
                f"</tr>"
            )

        rows_html = (
            "\n".join(table_rows)
            if table_rows
            else "<tr><td colspan='6' class='muted'>No assessments uploaded yet.</td></tr>"
        )

        body = f"""
        <div class="card">
          <h1>Upload Assessment (.zip)</h1>
          <p class="muted">Upload a compressed assessment folder containing <code>openround.json</code>, <code>README.md</code>, and <code>evaluation.md</code>.</p>
          <form method="post" action="/dashboard/upload-zip" enctype="multipart/form-data">
            <div class="row">
              <input type="text" name="assessment_id" placeholder="Existing assessment_id (optional)" />
              <input type="file" name="archive" accept=".zip" required />
              <button type="submit" class="btn">Upload &amp; Verify</button>
            </div>
          </form>
        </div>

        <div class="card">
          <h2>Assessments</h2>
          <table>
            <thead>
              <tr>
                <th>ID</th><th>Title</th><th>Revision</th><th>Status</th><th>Updated</th><th>Action</th>
              </tr>
            </thead>
            <tbody>{rows_html}</tbody>
          </table>
        </div>
        """
        self._send_html(200, _render_layout("Dashboard", body))

    def _handle_preview_page(self, assessment_id: str) -> None:
        conn = get_conn()
        try:
            asmt = conn.execute(
                "SELECT * FROM assessments WHERE assessment_id = ?",
                (assessment_id,),
            ).fetchone()
            if asmt is None:
                self._send_html(
                    404,
                    _render_layout(
                        "Assessment Not Found",
                        f"<div class='card'><h1>Assessment Not Found</h1><p><code>{html.escape(assessment_id)}</code> does not exist.</p><a class='btn' href='/'>Back to Dashboard</a></div>",
                    ),
                )
                return
            status_payload = self._build_status_payload(conn, assessment_id) or {}
        finally:
            conn.close()

        status = str(status_payload.get("status") or asmt["status"])
        title = html.escape(asmt["title"] or assessment_id)
        aid_esc = html.escape(assessment_id)
        rev = int(asmt["current_revision"])
        ver_id = html.escape(str(status_payload.get("verification_id") or "—"))
        locked_upload = html.escape(str(asmt["locked_upload_id"] or "—"))
        badge = f'<span style="{_status_badge_style(status)}">{html.escape(status)}</span>'

        lock_section = ""
        if status == "verified":
            lock_section = f"""
            <form method="post" action="/dashboard/assessments/{aid_esc}/lock" style="display:inline;">
              <button type="submit" class="btn btn-lock">Final Lock &amp; Publish</button>
            </form>
            """
        elif status == "locked_published":
            lock_section = f"<p><strong>Locked Upload:</strong> <code>{locked_upload}</code></p>"

        reupload_section = ""
        if status != "locked_published":
            reupload_section = f"""
            <div class="card">
              <h3>Upload New .zip Revision</h3>
              <form method="post" action="/dashboard/upload-zip" enctype="multipart/form-data">
                <input type="hidden" name="assessment_id" value="{aid_esc}" />
                <div class="row">
                  <input type="file" name="archive" accept=".zip" required />
                  <button type="submit" class="btn">Upload &amp; Verify Revision {rev + 1}</button>
                </div>
              </form>
            </div>
            """

        checks = status_payload.get("checks")
        checks_html = (
            f"<pre>{html.escape(json.dumps(checks, indent=2))}</pre>"
            if checks is not None
            else "<p class='muted'>No verification check output yet.</p>"
        )

        errors = status_payload.get("errors") or []
        error_html = ""
        if errors or status_payload.get("failed_gate") or status_payload.get("error_code"):
            err_lines = "".join(f"<li>{html.escape(str(e))}</li>" for e in errors)
            error_html = f"""
            <div class="error-box">
              <strong>Failed Gate:</strong> {html.escape(str(status_payload.get("failed_gate") or "—"))}
              &nbsp;|&nbsp;
              <strong>Error Code:</strong> {html.escape(str(status_payload.get("error_code") or "—"))}
              <ul>{err_lines}</ul>
            </div>
            """

        logs_tail = status_payload.get("logs_tail")
        if not logs_tail:
            logs_html = ""
        elif status in ("verified", "locked_published"):
            logs_html = (
                "<details style='margin-top:12px;'>"
                "<summary style='cursor:pointer;color:#475569;font-weight:600;'>"
                "View raw starter test logs (optional)"
                "</summary>"
                f"<pre>{html.escape(str(logs_tail))}</pre>"
                "</details>"
            )
        else:
            logs_html = f"<h3>Logs Tail</h3><pre>{html.escape(str(logs_tail))}</pre>"

        auto_refresh = (
            "<script>setTimeout(function(){ window.location.reload(); }, 2500);</script>"
            if status in ("verifying", "queued")
            else ""
        )

        body = f"""
        <p><a class="btn btn-secondary" href="/">&larr; All Assessments</a></p>
        <div class="card">
          <div class="row" style="justify-content:space-between;">
            <div>
              <h1 style="margin-bottom:4px;">{title}</h1>
              <div class="muted">ID: <code>{aid_esc}</code> &middot; Revision: <strong>{rev}</strong> &middot; Verification: <code>{ver_id}</code></div>
            </div>
            <div>{badge}</div>
          </div>
          <div style="margin-top:16px;">{lock_section}</div>
        </div>

        <div class="card">
          <h2>Verification Status</h2>
          {error_html}
          <h3>Checks</h3>
          {checks_html}
          {logs_html}
        </div>
        {reupload_section}
        {auto_refresh}
        """
        self._send_html(200, _render_layout(f"Preview {assessment_id}", body))

    def _parse_multipart_form(self) -> tuple[dict[str, str], bytes | None]:
        content_type = self.headers.get("Content-Type", "")
        raw_body, err = self._read_exact_body(limit=MAX_COMPRESSED_BYTES + 1024 * 1024)
        if err or raw_body is None:
            raise ValueError(err or "Failed to read form body")

        header_bytes = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
        msg = BytesParser(policy=email_default_policy).parsebytes(header_bytes + raw_body)
        if not msg.is_multipart():
            raise ValueError("Expected multipart/form-data request")

        fields: dict[str, str] = {}
        file_bytes: bytes | None = None
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            filename = part.get_filename()
            payload = part.get_payload(decode=True) or b""
            if filename is not None or name == "archive":
                if payload:
                    file_bytes = payload
            elif name:
                fields[name] = payload.decode("utf-8", errors="replace").strip()
        return fields, file_bytes

    def _handle_dashboard_zip_upload(self) -> None:
        try:
            fields, archive_bytes = self._parse_multipart_form()
        except ValueError as exc:
            self._send_html(
                400,
                _render_layout("Upload Error", f"<div class='error-box'>{html.escape(str(exc))}</div><p><a class='btn' href='/'>Back</a></p>"),
            )
            return

        if not archive_bytes:
            self._send_html(
                400,
                _render_layout("Upload Error", "<div class='error-box'>No .zip archive uploaded.</div><p><a class='btn' href='/'>Back</a></p>"),
            )
            return

        if len(archive_bytes) > MAX_COMPRESSED_BYTES:
            self._send_html(
                413,
                _render_layout("Upload Too Large", "<div class='error-box'>Archive exceeds 50 MB limit.</div><p><a class='btn' href='/'>Back</a></p>"),
            )
            return

        try:
            files_count = _count_zip_files(archive_bytes)
        except zipfile.BadZipFile:
            self._send_html(
                400,
                _render_layout("Invalid Zip", "<div class='error-box'>Uploaded file is not a valid .zip archive.</div><p><a class='btn' href='/'>Back</a></p>"),
            )
            return

        if files_count > MAX_FILES_COUNT:
            self._send_html(
                400,
                _render_layout("Too Many Files", f"<div class='error-box'>Archive contains {files_count} files (max {MAX_FILES_COUNT}).</div><p><a class='btn' href='/'>Back</a></p>"),
            )
            return

        sha256 = hashlib.sha256(archive_bytes).hexdigest()
        assessment_id = fields.get("assessment_id") or None
        now = utc_now_iso()

        conn = get_conn()
        try:
            if assessment_id:
                asmt = conn.execute(
                    "SELECT * FROM assessments WHERE assessment_id = ?",
                    (assessment_id,),
                ).fetchone()
                if asmt is None:
                    self._send_html(
                        404,
                        _render_layout("Not Found", f"<div class='error-box'>Assessment {html.escape(assessment_id)} not found.</div><p><a class='btn' href='/'>Back</a></p>"),
                    )
                    return
                if asmt["status"] == "locked_published":
                    self._send_html(
                        409,
                        _render_layout("Locked", f"<div class='error-box'>Assessment {html.escape(assessment_id)} is locked_published.</div><p><a class='btn' href='/assessments/{html.escape(assessment_id)}/preview'>Back</a></p>"),
                    )
                    return
                next_rev = int(asmt["current_revision"]) + 1
            else:
                assessment_id = f"asmt_{uuid.uuid4().hex[:8]}"
                next_rev = 1
                conn.execute(
                    "INSERT INTO assessments "
                    "(assessment_id, org_id, created_by, title, current_revision, status, locked_upload_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (assessment_id, "org_local", "web_user", None, 0, "draft", None, now, now),
                )

            upload_id = f"upl_{uuid.uuid4().hex[:8]}"
            s3_archive_uri = f"local-s3://{assessment_id}/rev_{next_rev}/archive.zip"
            dest_path = resolve_s3_uri(s3_archive_uri)
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=dest_path.parent, delete=False) as tmp:
                tmp.write(archive_bytes)
                tmp_path = Path(tmp.name)
            os.replace(tmp_path, dest_path)

            conn.execute(
                "INSERT INTO assessment_uploads "
                "(upload_id, assessment_id, revision, source_type, s3_archive_uri, sha256, size_bytes, files_count, status, error_code, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    upload_id,
                    assessment_id,
                    next_rev,
                    "web_zip",
                    s3_archive_uri,
                    sha256,
                    len(archive_bytes),
                    files_count,
                    "uploaded",
                    None,
                    now,
                ),
            )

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
                    upload_id,
                    next_rev,
                    "queued",
                    "HYGIENE_GATE",
                    None,
                    None,
                    None,
                    None,
                    None,
                    f"{self._base_url()}/assessments/{assessment_id}/preview",
                    None,
                    None,
                ),
            )
            conn.execute(
                "UPDATE assessments SET current_revision = ?, status = 'verifying', updated_at = ? "
                "WHERE assessment_id = ?",
                (next_rev, now, assessment_id),
            )
            conn.commit()
        finally:
            conn.close()

        self._redirect(f"/assessments/{assessment_id}/preview")

    def _handle_dashboard_lock(self, assessment_id: str) -> None:
        code, payload = self._perform_lock(assessment_id)
        if code == 200:
            self._redirect(f"/assessments/{assessment_id}/preview")
            return
        msg = payload.get("error", {}).get("message", "Unable to lock assessment")
        self._send_html(
            code,
            _render_layout(
                "Lock Error",
                f"<div class='error-box'>{html.escape(msg)}</div><p><a class='btn' href='/assessments/{html.escape(assessment_id)}/preview'>Back</a></p>",
            ),
        )


def _maybe_start_embedded_runner() -> None:
    if os.environ.get("OPENROUND_EMBED_RUNNER") != "1":
        return
    try:
        from runner.worker import run_forever
    except ImportError:
        return
    thread = threading.Thread(
        target=run_forever,
        daemon=True,
        name="openround-embedded-runner",
    )
    thread.start()


def create_server(host: str | None = None, port: int | None = None) -> OpenRoundHTTPServer:
    """Initialize SQLite schema and construct the ThreadingHTTPServer instance."""
    init_db()
    resolved_host = host or os.environ.get("OPENROUND_HOST", "127.0.0.1")
    resolved_port = port if port is not None else int(os.environ.get("OPENROUND_PORT", "8787"))
    return OpenRoundHTTPServer((resolved_host, resolved_port), OpenRoundHandler)


def run_server() -> None:
    """Start the OpenRound Control Plane HTTP server and optional embedded runner."""
    server = create_server()
    _maybe_start_embedded_runner()
    host, port = server.server_address[:2]
    print(f"OpenRound server listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    run_server()
