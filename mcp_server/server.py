"""STDIO JSON-RPC 2.0 MCP server exposing the 4 OpenRound assessment tools."""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

if __package__ in (None, ""):
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from mcp_server.client import OpenRoundClient
else:
    from .client import OpenRoundClient

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "openround-mcp", "version": "0.1.0"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_assessment_spec",
        "description": (
            "Return required files, limits, openround.json manifest schema, "
            "and starter README/evaluation markdown templates."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {},
        },
    },
    {
        "name": "push_assessment_folder",
        "description": (
            "Filter, validate, deterministically package (.tar.gz), and upload a local "
            "assessment folder to OpenRound."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["folder_path"],
            "properties": {
                "folder_path": {"type": "string"},
                "assessment_id": {"type": "string"},
            },
        },
    },
    {
        "name": "verify_assessment",
        "description": (
            "Enqueue verification for the latest uploaded revision of an assessment "
            "on the Dedicated Runner Server."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["assessment_id"],
            "properties": {
                "assessment_id": {"type": "string"},
            },
        },
    },
    {
        "name": "get_assessment_status",
        "description": (
            "Poll verification status, runner checks, logs, and preview/lock URLs "
            "for an assessment."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["assessment_id"],
            "properties": {
                "assessment_id": {"type": "string"},
            },
        },
    },
]


def _jsonrpc_result(request_id: Any, result: Any) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 success response."""
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _jsonrpc_error(
    request_id: Any,
    code: int,
    message: str,
    data: Any = None,
) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 error response."""
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": err}


class MCPServer:
    """Minimal STDIO JSON-RPC 2.0 MCP server for OpenRound."""

    def __init__(
        self,
        client: OpenRoundClient | None = None,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> None:
        self.client = client or OpenRoundClient()
        self.stdin = stdin if stdin is not None else sys.stdin
        self.stdout = stdout if stdout is not None else sys.stdout
        self.stderr = stderr if stderr is not None else sys.stderr

    def _log(self, message: str) -> None:
        """Write diagnostic logs strictly to stderr (never stdout)."""
        self.stderr.write(f"[openround-mcp] {message}\n")
        self.stderr.flush()

    def _write_response(self, payload: dict[str, Any]) -> None:
        """Write a single-line JSON-RPC response to stdout and flush immediately."""
        self.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self.stdout.flush()

    def _dispatch_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Execute one of the 4 MCP tools via OpenRoundClient."""
        if name == "get_assessment_spec":
            if arguments:
                return {
                    "error": {
                        "code": "INVALID_PARAMS",
                        "message": "get_assessment_spec takes no arguments.",
                    }
                }
            return self.client.get_spec()

        if name == "push_assessment_folder":
            folder_path = arguments.get("folder_path")
            assessment_id = arguments.get("assessment_id")
            if not isinstance(folder_path, str) or not folder_path.strip():
                return {
                    "error": {
                        "code": "INVALID_PARAMS",
                        "message": "'folder_path' must be a non-empty string.",
                    }
                }
            if assessment_id is not None and not isinstance(assessment_id, str):
                return {
                    "error": {
                        "code": "INVALID_PARAMS",
                        "message": "'assessment_id' must be a string when provided.",
                    }
                }
            extra = set(arguments) - {"folder_path", "assessment_id"}
            if extra:
                return {
                    "error": {
                        "code": "INVALID_PARAMS",
                        "message": f"Unexpected arguments: {', '.join(sorted(extra))}",
                    }
                }
            return self.client.push_folder(folder_path=folder_path, assessment_id=assessment_id)

        if name in ("verify_assessment", "get_assessment_status"):
            assessment_id = arguments.get("assessment_id")
            if not isinstance(assessment_id, str) or not assessment_id.strip():
                return {
                    "error": {
                        "code": "INVALID_PARAMS",
                        "message": "'assessment_id' must be a non-empty string.",
                    }
                }
            extra = set(arguments) - {"assessment_id"}
            if extra:
                return {
                    "error": {
                        "code": "INVALID_PARAMS",
                        "message": f"Unexpected arguments: {', '.join(sorted(extra))}",
                    }
                }
            if name == "verify_assessment":
                return self.client.verify_assessment(assessment_id=assessment_id)
            return self.client.get_assessment_status(assessment_id=assessment_id)

        return {
            "error": {
                "code": "UNKNOWN_TOOL",
                "message": f"Unknown tool: {name}",
            }
        }

    def handle_message(self, msg: Any) -> dict[str, Any] | None:
        """Process a parsed JSON-RPC message and return a response dict or None."""
        if not isinstance(msg, dict):
            return _jsonrpc_error(None, -32600, "Invalid Request: expected JSON object.")

        request_id = msg.get("id")
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            if request_id is None:
                return None
            return _jsonrpc_error(request_id, -32600, "Invalid Request: missing method.")

        # JSON-RPC notifications (no id, or notifications/*) do not receive responses.
        if method.startswith("notifications/") or "id" not in msg or request_id is None:
            return None

        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _jsonrpc_error(request_id, -32602, "Invalid params: expected JSON object.")

        if method == "initialize":
            return _jsonrpc_result(
                request_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            )

        if method == "ping":
            return _jsonrpc_result(request_id, {})

        if method == "tools/list":
            return _jsonrpc_result(request_id, {"tools": TOOLS})

        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return _jsonrpc_error(request_id, -32602, "Invalid params: missing tool name.")
            arguments = params.get("arguments")
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                return _jsonrpc_error(
                    request_id, -32602, "Invalid params: 'arguments' must be a JSON object."
                )

            try:
                res = self._dispatch_tool(tool_name, arguments)
            except Exception as exc:  # noqa: BLE001
                self._log(f"Unhandled error in tool {tool_name}: {exc}")
                res = {
                    "error": {
                        "code": "INTERNAL_ERROR",
                        "message": str(exc),
                    }
                }

            return _jsonrpc_result(
                request_id,
                {
                    "content": [{"type": "text", "text": json.dumps(res, indent=2)}],
                    "isError": "error" in res,
                },
            )

        return _jsonrpc_error(request_id, -32601, f"Method not found: {method}")

    def run(self) -> None:
        """Read JSON-RPC lines from stdin until EOF."""
        for raw_line in self.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                self._log(f"JSON parse error: {exc}")
                self._write_response(_jsonrpc_error(None, -32700, f"Parse error: {exc}"))
                continue

            response = self.handle_message(msg)
            if response is not None:
                self._write_response(response)


def main() -> None:
    """Entrypoint for the OpenRound STDIO MCP server."""
    MCPServer().run()


if __name__ == "__main__":
    main()
