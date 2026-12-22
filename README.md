# OpenRound Custom Assessment MCP & Runner

Local-first MVP implementing OpenRound's MCP-driven assessment creation pipeline:
- **Shared Core (`openround_core/`)** — Canonical spec contracts, SQLite schema/store, domain models (`Assessment`, `AssessmentUpload`, `VerificationJob`), and role-segregated repository (`AssessmentRepository`, `VerificationQueueRepository`).
- **Control Plane + Web Dashboard (`server/`)** — REST API, `AssessmentService`, `.openround_s3/` local object storage, and HTML dashboard + `.zip` upload UI.
- **Dedicated Runner (`runner/`)** — Pulls uploaded archives from `.openround_s3/` into isolated temp workspaces and runs Gates 1–4 (Hygiene → Manifest → Setup/Docker → Locked Tests).
- **Local STDIO MCP Server (`mcp_server/`)** — Exposes `get_assessment_spec`, `push_assessment_folder`, `verify_assessment`, and `get_assessment_status` over JSON-RPC 2.0 STDIO.

## Quick Start (Local)

### 1. Start the Backend Server + Dedicated Runner
Option A — Run as two separate processes:
```powershell
python server/app.py
python -m runner.worker
```

Option B — Run in a single process with embedded runner:
```powershell
$env:OPENROUND_EMBED_RUNNER="1"; python server/app.py
```

Open the Web Dashboard at `http://127.0.0.1:8787/`.

### 2. Connect Your IDE Agent (MCP Config)
Add this to your Cursor / Claude Code / Antigravity `mcp_config.json` (leave `OPENROUND_API_TOKEN` empty for local dev; set `OPENROUND_REQUIRE_AUTH=true` and `OPENROUND_API_TOKEN=<secret>` when enforcing auth):

```json
{
  "mcpServers": {
    "openround": {
      "command": "python",
      "args": [
        "-u",
        "<path-to-OpenRound>/mcp_server/server.py"
      ],
      "env": {
        "OPENROUND_API_URL": "http://127.0.0.1:8787",
        "OPENROUND_API_TOKEN": ""
      }
    }
  }
}
```

### 3. Run Unit & End-to-End Tests
Run with the local sandbox runner (`OPENROUND_RUNNER_MODE=local`, no Docker daemon required):
```powershell
$env:OPENROUND_RUNNER_MODE="local"; python -m unittest discover -s tests -v
```
