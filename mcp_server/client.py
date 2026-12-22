"""HTTP client for the OpenRound Control Plane API using Python stdlib only."""

from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .packager import PackageError, package_folder

DEFAULT_API_URL = "http://127.0.0.1:8787"
DEFAULT_TIMEOUT_SEC = 180.0


def _normalize_http_error(exc: urllib.error.HTTPError) -> dict[str, Any]:
    """Parse an HTTPError body into a structured {'error': {...}} dict."""
    raw_text = ""
    try:
        raw_bytes = exc.read()
        raw_text = raw_bytes.decode("utf-8", errors="replace").strip()
    except OSError:
        raw_text = ""

    if raw_text:
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            parsed = None

        if isinstance(parsed, dict):
            if isinstance(parsed.get("error"), dict):
                error_obj = dict(parsed["error"])
                error_obj.setdefault("status_code", exc.code)
                error_obj.setdefault("code", f"HTTP_{exc.code}")
                error_obj.setdefault("message", exc.reason or f"HTTP {exc.code}")
                return {"error": error_obj}

            if "detail" in parsed:
                detail = parsed["detail"]
                if isinstance(detail, dict):
                    error_obj = dict(detail)
                    error_obj.setdefault("status_code", exc.code)
                    error_obj.setdefault("code", f"HTTP_{exc.code}")
                    error_obj.setdefault("message", str(detail))
                    return {"error": error_obj}
                return {
                    "error": {
                        "code": parsed.get("code", f"HTTP_{exc.code}"),
                        "message": str(detail),
                        "status_code": exc.code,
                    }
                }

            return {
                "error": {
                    "code": parsed.get("code", f"HTTP_{exc.code}"),
                    "message": parsed.get("message", raw_text),
                    "status_code": exc.code,
                    "details": parsed,
                }
            }

    return {
        "error": {
            "code": "UNAUTHORIZED" if exc.code == 401 else f"HTTP_{exc.code}",
            "message": raw_text or exc.reason or f"HTTP {exc.code}",
            "status_code": exc.code,
        }
    }


def _is_timeout_error(exc: BaseException) -> bool:
    """Return True if exception represents a socket/request timeout."""
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(
        exc.reason, (TimeoutError, socket.timeout)
    ):
        return True
    return False


class OpenRoundClient:
    """Stdlib HTTP client communicating with the OpenRound Control Plane API."""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_SEC,
    ) -> None:
        env_url = os.environ.get("OPENROUND_API_URL", DEFAULT_API_URL).strip()
        resolved_url = (base_url if base_url is not None else env_url) or DEFAULT_API_URL
        self.base_url = resolved_url.rstrip("/")

        env_token = os.environ.get("OPENROUND_API_TOKEN", "").strip()
        resolved_token = (token if token is not None else env_token).strip()
        self.token = resolved_token
        self.timeout = timeout

    def _same_origin(self, target_url: str) -> bool:
        """Check whether target_url shares scheme and netloc with base_url."""
        base_parts = urllib.parse.urlparse(self.base_url)
        target_parts = urllib.parse.urlparse(target_url)
        return (
            base_parts.scheme == target_parts.scheme
            and base_parts.netloc == target_parts.netloc
        )

    def _resolve_url(self, path_or_url: str) -> str:
        """Resolve a relative API path against base_url, or pass through full URLs."""
        if path_or_url.startswith(("http://", "https://")):
            return path_or_url
        if not path_or_url.startswith("/"):
            path_or_url = "/" + path_or_url
        return f"{self.base_url}{path_or_url}"

    def _request_json(
        self,
        method: str,
        path_or_url: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send an HTTP request expecting a JSON object response."""
        url = self._resolve_url(path_or_url)
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "openround-mcp/0.1.0",
        }
        if self.token and self._same_origin(url):
            headers["Authorization"] = f"Bearer {self.token}"

        data: bytes | None = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            return _normalize_http_error(exc)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if _is_timeout_error(exc):
                return {
                    "error": {
                        "code": "REQUEST_TIMEOUT",
                        "message": f"Request to {url} timed out: {exc}",
                    }
                }
            return {
                "error": {
                    "code": "CONNECTION_ERROR",
                    "message": f"Failed to connect to {url}: {exc}",
                }
            }

        if not raw_bytes:
            return {}

        raw_text = raw_bytes.decode("utf-8", errors="replace").strip()
        if not raw_text:
            return {}

        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            return {
                "error": {
                    "code": "INVALID_RESPONSE",
                    "message": f"Invalid JSON response from {url}: {exc}",
                }
            }

        if not isinstance(parsed, dict):
            return {
                "error": {
                    "code": "INVALID_RESPONSE",
                    "message": f"Expected JSON object from {url}, got {type(parsed).__name__}.",
                }
            }
        return parsed

    def _put_archive(self, upload_url: str, archive_bytes: bytes) -> dict[str, Any]:
        """Stream archive bytes via HTTP PUT to the presigned or local upload URL."""
        url = self._resolve_url(upload_url)
        headers: dict[str, str] = {
            "Content-Type": "application/gzip",
            "Content-Length": str(len(archive_bytes)),
            "User-Agent": "openround-mcp/0.1.0",
        }
        if self.token and self._same_origin(url):
            headers["Authorization"] = f"Bearer {self.token}"

        req = urllib.request.Request(url, data=archive_bytes, headers=headers, method="PUT")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            return _normalize_http_error(exc)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if _is_timeout_error(exc):
                return {
                    "error": {
                        "code": "REQUEST_TIMEOUT",
                        "message": f"Archive upload timed out: {exc}",
                    }
                }
            return {
                "error": {
                    "code": "UPLOAD_FAILED",
                    "message": f"Archive upload failed: {exc}",
                }
            }
        return {}

    def get_spec(self) -> dict[str, Any]:
        """Fetch OpenRound assessment manifest schema, limits, and starter templates."""
        return self._request_json("GET", "/v1/assessments/spec")

    def push_folder(
        self,
        folder_path: str,
        assessment_id: str | None = None,
    ) -> dict[str, Any]:
        """Package a local assessment folder and upload it to OpenRound."""
        try:
            pkg = package_folder(folder_path)
        except PackageError as exc:
            return exc.to_error_dict()

        init_payload: dict[str, Any] = {
            "sha256": pkg.sha256,
            "size_bytes": pkg.compressed_size_bytes,
            "files_count": pkg.files_count,
            "assessment_id": assessment_id,
            "source_type": "mcp",
        }
        if pkg.title:
            init_payload["title"] = pkg.title
        init_resp = self._request_json("POST", "/v1/assessments/uploads/init", init_payload)
        if "error" in init_resp:
            return init_resp

        if init_resp.get("status") == "no_changes_detected":
            return init_resp

        upload_url = init_resp.get("upload_url")
        upload_id = init_resp.get("upload_id")
        if not isinstance(upload_url, str) or not upload_url or not isinstance(upload_id, str) or not upload_id:
            return {
                "error": {
                    "code": "INVALID_RESPONSE",
                    "message": "Server upload init response missing upload_id or upload_url.",
                }
            }

        put_resp = self._put_archive(upload_url, pkg.archive_bytes)
        if "error" in put_resp:
            return put_resp

        encoded_upload_id = urllib.parse.quote(upload_id, safe="")
        complete_resp = self._request_json(
            "POST",
            f"/v1/assessments/uploads/{encoded_upload_id}/complete",
            {},
        )
        if "error" in complete_resp:
            return complete_resp

        merged = dict(complete_resp)
        merged["stripped_paths"] = pkg.stripped_paths
        merged["files_uploaded"] = pkg.files_count
        return merged

    def verify_assessment(self, assessment_id: str) -> dict[str, Any]:
        """Enqueue verification for the latest uploaded revision of assessment_id."""
        if not isinstance(assessment_id, str) or not assessment_id.strip():
            return {
                "error": {
                    "code": "INVALID_PARAMS",
                    "message": "assessment_id must be a non-empty string.",
                }
            }
        encoded_id = urllib.parse.quote(assessment_id.strip(), safe="")
        return self._request_json("POST", f"/v1/assessments/{encoded_id}/verify", {})

    def get_assessment_status(self, assessment_id: str) -> dict[str, Any]:
        """Fetch current upload and verification status for assessment_id."""
        if not isinstance(assessment_id, str) or not assessment_id.strip():
            return {
                "error": {
                    "code": "INVALID_PARAMS",
                    "message": "assessment_id must be a non-empty string.",
                }
            }
        encoded_id = urllib.parse.quote(assessment_id.strip(), safe="")
        return self._request_json("GET", f"/v1/assessments/{encoded_id}/status")
