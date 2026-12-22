"""OpenRound Control Plane HTTP API router and server entrypoint."""

from __future__ import annotations

import html
import json
import os
import re
import secrets
import sys
import threading
import traceback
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

from openround_core.contracts import LIMITS, get_spec_payload
from openround_core.store import init_db
from .service import AssessmentService, ServiceError
from .views import render_dashboard, render_layout, render_preview_page

MAX_COMPRESSED_BYTES = LIMITS["max_compressed_size_bytes"]
_SAFE_HOST_RE = re.compile(r"^([A-Za-z0-9.\-]+|\[[0-9A-Fa-f:]+\])(:\d{1,5})?$")
SERVICE = AssessmentService()


class OpenRoundHTTPServer(ThreadingHTTPServer):
    """Multi-threaded HTTP server with address reuse and daemon worker threads."""

    allow_reuse_address = True
    daemon_threads = True


class OpenRoundHandler(BaseHTTPRequestHandler):
    """Thin HTTP adapter delegating assessment operations to AssessmentService."""

    server_version = "OpenRoundHTTP/0.2"

    def setup(self) -> None:
        self.timeout = 30.0
        super().setup()

    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write(
            f"{self.address_string()} - - [{self.log_date_time_string()}] {format % args}\n"
        )

    def _base_url(self) -> str:
        configured = os.environ.get("OPENROUND_PUBLIC_BASE_URL", "").strip()
        if configured:
            return configured.rstrip("/")
        host_hdr = (self.headers.get("Host") or "").strip()
        if host_hdr and _SAFE_HOST_RE.match(host_hdr):
            return f"http://{host_hdr}"
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def _send_json(self, status_code: int, payload: Any) -> None:
        raw = json.dumps(payload, indent=2).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_error_json(self, status_code: int, code: str, message: str) -> None:
        self._send_json(status_code, {"error": {"code": code, "message": message}})

    def _send_html(self, status_code: int, html_body: str) -> None:
        raw = html_body.encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_exact_body(self, limit: int, *, require_length: bool = False) -> tuple[bytes | None, str | None]:
        if "Transfer-Encoding" in self.headers:
            return None, "Transfer-Encoding is not supported"
        cl_hdr = self.headers.get("Content-Length")
        if cl_hdr is None:
            if require_length:
                return None, "LENGTH_REQUIRED"
            return b"", None
        try:
            length = int(cl_hdr)
        except ValueError:
            return None, "Invalid Content-Length header"
        if length < 0:
            return None, "Negative Content-Length header"
        if length > limit:
            return None, "SIZE_LIMIT_EXCEEDED"
        data = self.rfile.read(length)
        if len(data) != length:
            return None, "Incomplete request body"
        return data, None

    def _read_json_body(self) -> tuple[dict[str, Any] | None, bool]:
        data, err = self._read_exact_body(limit=1024 * 1024)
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

    def _auth_org_id(self) -> str:
        if os.environ.get("OPENROUND_REQUIRE_AUTH", "false").lower() == "true":
            return "org_auth"
        return "org_local"
    def _check_auth(self, path: str) -> bool:
        if path == "/health":
            return True
        if os.environ.get("OPENROUND_REQUIRE_AUTH", "false").lower() != "true":
            return True
        expected = os.environ.get("OPENROUND_API_TOKEN", "")
        if not expected:
            # Fail closed when auth is required but no token is configured.
            self._send_error_json(401, "UNAUTHORIZED", "Authentication required but server token is unconfigured")
            return False
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[len("Bearer ") :].strip()
            if secrets.compare_digest(token, expected):
                return True
        self._send_error_json(401, "UNAUTHORIZED", "Invalid or missing Bearer token")
        return False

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
                self._send_json(200, {"assessments": SERVICE.list_assessments(org_id=self._auth_org_id())})
            elif path.startswith("/v1/assessments/") and path.endswith("/status"):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[0] == "v1" and parts[1] == "assessments" and parts[3] == "status":
                    self._send_json(200, SERVICE.get_status_payload(unquote(parts[2]), self._base_url(), org_id=self._auth_org_id()))
                else:
                    self._send_error_json(404, "NOT_FOUND", "Endpoint not found")
            elif path == "/":
                self._send_html(200, render_dashboard(SERVICE.list_assessments(org_id=self._auth_org_id())))
            elif path.startswith("/assessments/") and path.endswith("/preview"):
                parts = path.strip("/").split("/")
                if len(parts) == 3 and parts[0] == "assessments" and parts[2] == "preview":
                    aid = unquote(parts[1])
                    try:
                        payload = SERVICE.get_status_payload(aid, self._base_url(), org_id=self._auth_org_id())
                        self._send_html(200, render_preview_page(aid, payload))
                    except ServiceError as exc:
                        self._send_html(
                            exc.http_status,
                            render_layout(
                                "Assessment Not Found",
                                f"<div class='card'><h1>Assessment Not Found</h1><p>{html.escape(exc.message)}</p>"
                                f"<a class='btn' href='/'>Back to Dashboard</a></div>",
                            ),
                        )
                else:
                    self._send_html(404, render_layout("Not Found", "<h1>404 Not Found</h1>"))
            else:
                if path.startswith("/v1/"):
                    self._send_error_json(404, "NOT_FOUND", "Endpoint not found")
                else:
                    self._send_html(404, render_layout("Not Found", "<h1>404 Not Found</h1>"))
        except ServiceError as exc:
            self._send_json(exc.http_status, exc.to_payload())
        except Exception:  # pragma: no cover
            traceback.print_exc(file=sys.stderr)
            self._send_error_json(500, "INTERNAL_ERROR", "Internal server error")

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if not self._check_auth(path):
            return
        try:
            if path == "/v1/assessments/uploads/init":
                body, ok = self._read_json_body()
                if not ok or body is None:
                    return
                auth_enforced = os.environ.get("OPENROUND_REQUIRE_AUTH", "false").lower() == "true"
                resolved_org = self._auth_org_id() if auth_enforced else str(body.get("org_id") or "org_local")
                resolved_user = "token_user" if auth_enforced else str(body.get("created_by") or "user_local")
                res = SERVICE.init_upload(
                    sha256=body.get("sha256", ""),
                    size_bytes=body.get("size_bytes"),
                    files_count=body.get("files_count"),
                    base_url=self._base_url(),
                    assessment_id=body.get("assessment_id"),
                    source_type=body["source_type"] if "source_type" in body else "mcp",
                    org_id=resolved_org,
                    created_by=resolved_user,
                    title=body.get("title"),
                )
                self._send_json(200, res)
            elif path.startswith("/v1/assessments/uploads/") and path.endswith("/complete"):
                parts = path.strip("/").split("/")
                if len(parts) == 5 and parts[2] == "uploads" and parts[4] == "complete":
                    self._send_json(200, SERVICE.complete_upload(unquote(parts[3]), org_id=self._auth_org_id()))
                else:
                    self._send_error_json(404, "NOT_FOUND", "Endpoint not found")
            elif path.startswith("/v1/assessments/") and path.endswith("/verify"):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[1] == "assessments" and parts[3] == "verify":
                    self._send_json(202, SERVICE.enqueue_verification(unquote(parts[2]), self._base_url(), org_id=self._auth_org_id()))
                else:
                    self._send_error_json(404, "NOT_FOUND", "Endpoint not found")
            elif path.startswith("/v1/assessments/") and path.endswith("/lock"):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[1] == "assessments" and parts[3] == "lock":
                    self._send_json(200, SERVICE.lock_assessment(unquote(parts[2]), org_id=self._auth_org_id()))
                else:
                    self._send_error_json(404, "NOT_FOUND", "Endpoint not found")
            elif path == "/dashboard/upload-zip":
                try:
                    fields, archive_bytes = self._parse_multipart_form()
                    aid = SERVICE.ingest_dashboard_zip(
                        archive_bytes=archive_bytes or b"",
                        base_url=self._base_url(),
                        assessment_id=fields.get("assessment_id") or None,
                        org_id=self._auth_org_id(),
                    )
                    self._redirect(f"/assessments/{aid}/preview")
                except (ValueError, ServiceError) as exc:
                    status_code = exc.http_status if isinstance(exc, ServiceError) else 400
                    msg = exc.message if isinstance(exc, ServiceError) else str(exc)
                    self._send_html(
                        status_code,
                        render_layout("Upload Error", f"<div class='error-box'>{html.escape(msg)}</div><p><a class='btn' href='/'>Back</a></p>"),
                    )
            elif path.startswith("/dashboard/assessments/") and path.endswith("/lock"):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[1] == "assessments" and parts[3] == "lock":
                    aid = unquote(parts[2])
                    try:
                        SERVICE.lock_assessment(aid, org_id=self._auth_org_id())
                        self._redirect(f"/assessments/{aid}/preview")
                    except ServiceError as exc:
                        self._send_html(
                            exc.http_status,
                            render_layout(
                                "Lock Error",
                                f"<div class='error-box'>{html.escape(exc.message)}</div>"
                                f"<p><a class='btn' href='/assessments/{html.escape(aid)}/preview'>Back</a></p>",
                            ),
                        )
                else:
                    self._send_html(404, render_layout("Not Found", "<h1>404 Not Found</h1>"))
            else:
                self._send_error_json(404, "NOT_FOUND", "Endpoint not found")
        except ServiceError as exc:
            self._send_json(exc.http_status, exc.to_payload())
        except Exception:  # pragma: no cover
            traceback.print_exc(file=sys.stderr)
            self._send_error_json(500, "INTERNAL_ERROR", "Internal server error")

    def do_PUT(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if not self._check_auth(path):
            return
        try:
            if path.startswith("/v1/storage/upload/"):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[0] == "v1" and parts[1] == "storage" and parts[2] == "upload":
                    upload_id = unquote(parts[3])
                    auth_org = self._auth_org_id()
                    data, err = self._read_exact_body(limit=MAX_COMPRESSED_BYTES, require_length=True)
                    if err == "LENGTH_REQUIRED":
                        SERVICE.mark_upload_failed(upload_id, "UPLOAD_FAILED", org_id=auth_org)
                        self._send_error_json(411, "LENGTH_REQUIRED", "Content-Length header is required")
                        return
                    if err == "SIZE_LIMIT_EXCEEDED":
                        SERVICE.mark_upload_failed(upload_id, "SIZE_LIMIT_EXCEEDED", org_id=auth_org)
                        self._send_error_json(413, "SIZE_LIMIT_EXCEEDED", f"Archive exceeds {MAX_COMPRESSED_BYTES} bytes")
                        return
                    if err or data is None:
                        SERVICE.mark_upload_failed(upload_id, "UPLOAD_FAILED", org_id=auth_org)
                        self._send_error_json(400, "UPLOAD_FAILED", err or "Failed to read upload body")
                        return
                    self._send_json(200, SERVICE.store_upload_bytes(upload_id, data, org_id=auth_org))
                    return
            self._send_error_json(404, "NOT_FOUND", "Endpoint not found")
        except ServiceError as exc:
            self._send_json(exc.http_status, exc.to_payload())
        except Exception:  # pragma: no cover
            traceback.print_exc(file=sys.stderr)
            self._send_error_json(500, "INTERNAL_ERROR", "Internal server error")


def _maybe_start_embedded_runner() -> None:
    if os.environ.get("OPENROUND_EMBED_RUNNER") != "1":
        return
    try:
        from runner.worker import run_forever
    except ImportError:
        return
    threading.Thread(target=run_forever, daemon=True, name="openround-embedded-runner").start()


def create_server(host: str | None = None, port: int | None = None) -> OpenRoundHTTPServer:
    """Initialize SQLite schema and construct the ThreadingHTTPServer instance."""
    init_db()
    resolved_host = host or os.environ.get("OPENROUND_HOST", "127.0.0.1")
    resolved_port = port if port is not None else int(os.environ.get("OPENROUND_PORT", "8787"))
    return OpenRoundHTTPServer((resolved_host, resolved_port), OpenRoundHandler)


def run_server() -> None:
    """Start the OpenRound Control Plane HTTP server and optional embedded runner."""
    server = create_server()
    ttl_days = int(os.environ.get("OPENROUND_TTL_DAYS", "14"))
    if ttl_days > 0:
        SERVICE.cleanup_expired_artifacts(retention_days=ttl_days)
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
