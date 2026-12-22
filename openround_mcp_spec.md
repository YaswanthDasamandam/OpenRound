# OpenRound Assessment Creation — MCP Server, Storage & Verification Specification

> **Summary:** OpenRound runs zero authoring LLMs on its backend. Hiring managers run a local STDIO MCP server (`openround-mcp`) from their IDE agent (Cursor, Claude Code, OpenCode, Antigravity) using an API Bearer token—or upload a `.zip` archive in the Web Dashboard.  
> Every upload stores a filtered archive in object storage (`upload_id`), and a Dedicated Runner Server pulls that archive into an isolated temporary folder, prepares the Docker container, and runs the assessment commands.  
> See [assessment_lifecycle.md](./assessment_lifecycle.md) for table schemas and status enums.

### Local MVP vs. Production Target
| Layer | Local MVP (Implemented in Repo) | Production Target |
| :--- | :--- | :--- |
| **MCP Client** | Python STDIO (`python -u mcp_server/server.py`, `openround-mcp`) | Packaged CLI (`npx -y @openround/mcp`) |
| **Object Store** | Local filesystem directory (`.openround_s3/`, `local-s3://...`) + `/v1/storage/upload/{upload_id}` | Presigned AWS S3 PUT/GET (`s3://...`) |
| **Status Store** | SQLite WAL (`openround.db`) | PostgreSQL (`FOR UPDATE SKIP LOCKED`) |
| **Auth** | Optional (`OPENROUND_REQUIRE_AUTH=false` in local dev) | Required org-scoped Bearer/JWT + OIDC dashboard sessions |

---

## 1. End-to-End Architecture

```mermaid
flowchart LR
    DEV["Hiring Manager + IDE Agent"] -->|"STDIO MCP + OPENROUND_API_TOKEN"| MCP["openround-mcp (4 Tools)"]
    WEB["Web Dashboard (.zip Upload)"] -->|"Same Control Plane API"| API["OpenRound Control Plane API"]
    MCP -->|"1. Strip ignored files, hash archive, call uploads/init"| API
    MCP -->|"2. PUT archive to presigned upload_url"| S3[("Object Store (local-s3 / S3)")]
    MCP -->|"3. POST uploads/complete + verify"| API
    API -->|"4. Enqueue Verify Job"| RUN["Dedicated Runner Server"]
    S3 -->|"5. Pull Archive Into Temporary Folder"| RUN
    RUN -->|"6. Run container commands and write status"| DB[("Status Store (SQLite / Postgres)")]
    MCP -->|"7. Poll get_assessment_status"| API
    WEB -->|"8. POST /lock"| API
    API -->|"9. Transition to locked_published"| LIVE["locked_published"]
```

---

## 2. Assessment Folder Layout and `openround.json` Schema

Every assessment folder must contain three root files: `openround.json` (runner and metadata manifest), `README.md` (candidate-facing task instructions), and `evaluation.md` (internal grading rubric stripped from `candidate_bundle.tar.gz`).

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "OpenRoundAssessmentManifest",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "title",
    "difficulty",
    "time_limit_minutes",
    "tags",
    "docker",
    "setup_command",
    "test_command",
    "locked_test_files",
    "expected_starter_outcome",
    "timeout_sec"
  ],
  "properties": {
    "title": { "type": "string", "minLength": 5, "maxLength": 120 },
    "difficulty": { "type": "string", "enum": ["easy", "medium", "hard"] },
    "time_limit_minutes": {
      "type": "integer",
      "minimum": 15,
      "maximum": 240,
      "description": "Candidate assessment duration in minutes; does not affect runner verification timeout."
    },
    "tags": {
      "type": "array",
      "minItems": 1,
      "maxItems": 12,
      "items": { "type": "string", "minLength": 1, "maxLength": 40 }
    },
    "docker": {
      "type": "object",
      "additionalProperties": false,
      "description": "Specify either a prebuilt registry image (docker.image) or a relative Dockerfile path inside the assessment root (docker.dockerfile; '..' disallowed; build context is assessment root).",
      "oneOf": [
        { "required": ["image"] },
        { "required": ["dockerfile"] }
      ],
      "properties": {
        "image": { "type": "string", "minLength": 1 },
        "dockerfile": { "type": "string", "minLength": 1 }
      }
    },
    "setup_command": {
      "type": "string",
      "minLength": 1,
      "maxLength": 500,
      "description": "Shell command executed via 'sh -c' in /workspace before locking tests. Must exit 0."
    },
    "run_command": {
      "type": "string",
      "minLength": 1,
      "maxLength": 500,
      "description": "Optional shell command to start the application during candidate sessions or dashboard preview; not executed during runner verification."
    },
    "test_command": {
      "type": "string",
      "minLength": 1,
      "maxLength": 500,
      "description": "Shell command executed via 'sh -c' in /workspace with locked_test_files read-only."
    },
    "locked_test_files": {
      "type": "array",
      "minItems": 1,
      "items": { "type": "string", "minLength": 1 },
      "description": "Non-empty array of exact relative file paths (no globs, no '..') that must exist and are chmodded 444 before test_command runs."
    },
    "expected_starter_outcome": {
      "type": "string",
      "enum": ["fail", "pass"],
      "description": "Expected test_command result on the unmodified starter workspace: 'pass' requires exit code 0; 'fail' requires non-zero exit code prior to timeout or harness error."
    },
    "reference_solution_dir": {
      "type": "string",
      "minLength": 1,
      "description": "Optional relative folder containing working reference solution files to verify solvability (0% -> 100%). Stripped from candidate bundle."
    },
    "timeout_sec": {
      "type": "integer",
      "minimum": 10,
      "maximum": 300,
      "description": "Maximum wall-clock seconds allowed per command execution (setup_command, starter test_command, and reference test_command each get up to timeout_sec)."
    }
  }
}
```

See [example_assessment/openround.json](./example_assessment/openround.json), [example_assessment/README.md](./example_assessment/README.md), and [example_assessment/evaluation.md](./example_assessment/evaluation.md).

---

## 3. Ignore Rules & Size Caps

Before packaging, `push_assessment_folder` (and server-side Gate 1 hygiene checks for Web `.zip` uploads) enforces exclusions for:
- **Directories:** `.git/`, `.hg/`, `.svn/`, `node_modules/`, `.venv/`, `venv/`, `__pycache__/`, `.pytest_cache/`, `.mypy_cache/`, `.ruff_cache/`, `dist/`, `build/`, `target/`, `.next/`, `.turbo/`, `coverage/`
- **Secret files & patterns:** `.env`, `.env.local`, `.env.development`, `.env.production`, `.env.test`, `*.pem`, `*.key`, `id_rsa`, `id_ed25519`
- **Local ignore files:** `.gitignore` and `.openroundignore` at the assessment root (hardcoded directory and secret rules take precedence and cannot be re-included).

**Hard Caps:** compressed archive `<= 50 MiB` (`52,428,800` bytes), cumulative uncompressed files `<= 250 MiB` (`262,144,000` bytes), `<= 5,000` files, uncompressed single file `<= 5 MiB` (`5,242,880` bytes).

---

## 4. MCP Tools Specification (4 Core Tools)

**Auth & Setup:** Set `OPENROUND_API_URL` (default `http://127.0.0.1:8787`) and optional `OPENROUND_API_TOKEN` on the local STDIO MCP process. When `OPENROUND_REQUIRE_AUTH=true`, `@openround/mcp` / `openround-mcp` sends `Authorization: Bearer <OPENROUND_API_TOKEN>` to Control Plane endpoints.

### Agent Authoring Rule (`InitializeResult.instructions` + `get_assessment_spec`)
After receiving MCP `InitializeResult.instructions` or calling `get_assessment_spec`, the IDE agent must:
1. **Infer repository fields** by inspecting the local folder (`docker`, `setup_command`, `test_command`, `run_command`, `locked_test_files`, `tags`). Do not prompt the user for values determinable from files.
2. **Prompt the user only for missing product requirements:** `difficulty` (`easy` | `medium` | `hard`), `expected_starter_outcome` (`fail` | `pass`), whether to create `reference_solution_dir`, and task focus for `README.md` / `evaluation.md`. If the user already provided these or requested defaults, use `difficulty = "medium"`, `expected_starter_outcome = "fail"`, `timeout_sec = 120`, write the files, and call `push_assessment_folder`.
3. **Default `time_limit_minutes` by `difficulty`:** `easy = 45`, `medium = 90`, `hard = 150`.

### Tool 1: `get_assessment_spec`
- **Input Schema:** `{ "type": "object", "additionalProperties": false, "properties": {} }`
- **Output Example:**
  ```json
  {
    "required_files": ["openround.json", "README.md", "evaluation.md"],
    "limits": {
      "max_compressed_size_mb": 50,
      "max_compressed_size_bytes": 52428800,
      "max_uncompressed_size_mb": 250,
      "max_uncompressed_size_bytes": 262144000,
      "max_files": 5000,
      "max_single_file_mb": 5,
      "max_single_file_bytes": 5242880,
      "max_timeout_sec": 300
    },
    "ignored_directories": [".git", "node_modules", ".venv"],
    "ignored_secret_patterns": [".env", "*.pem", "*.key", "id_rsa", "id_ed25519"],
    "difficulty_calibration": {
      "easy": { "default_time_limit_minutes": 45 },
      "medium": { "default_time_limit_minutes": 90 },
      "hard": { "default_time_limit_minutes": 150 }
    },
    "authoring_guidelines": { "rule": "Ask the user ONLY for missing intent fields..." },
    "manifest_schema": { "$schema": "https://json-schema.org/draft/2020-12/schema" },
    "templates": {
      "readme_markdown": "# Assessment Title\n...",
      "evaluation_markdown": "# Evaluator Guide...\n..."
    }
  }
  ```

### Tool 2: `push_assessment_folder`
Filters `folder_path`, validates `openround.json` and required files locally, builds a deterministic `.tar.gz` (`mtime=0`, sorted entries), computes its 64-char `sha256`, calls `uploads/init` (returning `no_changes_detected` if unchanged), uploads bytes to `upload_url`, and calls `uploads/{upload_id}/complete`. If `assessment_id` is omitted, creates a new assessment at `revision = 1`; if provided, creates `revision = N + 1` (or returns `ASSESSMENT_LOCKED`).

- **Input Schema:**
  ```json
  {
    "type": "object",
    "additionalProperties": false,
    "required": ["folder_path"],
    "properties": {
      "folder_path": { "type": "string" },
      "assessment_id": { "type": "string" }
    }
  }
  ```
- **Output (`uploaded`):**
  ```json
  {
    "assessment_id": "asmt_8812",
    "upload_id": "upl_3019",
    "revision": 2,
    "status": "uploaded",
    "sha256": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
    "compressed_size_bytes": 14820,
    "s3_archive_uri": "local-s3://asmt_8812/uploads/upl_3019/archive.tar.gz",
    "files_uploaded": 9,
    "stripped_paths": [".git/", ".env", "__pycache__/"],
    "next_step": "Call verify_assessment with assessment_id='asmt_8812'."
  }
  ```
- **Output (`no_changes_detected`):**
  ```json
  {
    "assessment_id": "asmt_8812",
    "revision": 2,
    "status": "no_changes_detected",
    "sha256": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
    "current_verification_status": "verified"
  }
  ```
- **Error Envelope & Codes:**
  `{ "error": { "code": "SIZE_LIMIT_EXCEEDED", "message": "...", "details": {} } }`
  Codes: `UNAUTHORIZED`, `INVALID_PARAMS`, `INVALID_FOLDER_PATH`, `EMPTY_FOLDER`, `MISSING_REQUIRED_FILE`, `INVALID_MANIFEST`, `SINGLE_FILE_TOO_LARGE`, `FILE_COUNT_EXCEEDED`, `SIZE_LIMIT_EXCEEDED`, `ASSESSMENT_NOT_FOUND`, `ASSESSMENT_LOCKED`, `CHECKSUM_MISMATCH`, `ARCHIVE_NOT_FOUND`, `UPLOAD_FAILED`, `INVALID_UPLOAD_STATE`, `CONNECTION_ERROR`, `REQUEST_TIMEOUT`.

### Tool 3: `verify_assessment`
Enqueues verification on the Dedicated Runner Server (superseding any older `queued`/`verifying` jobs for that `assessment_id`).
- **Input Schema:** `{ "type": "object", "additionalProperties": false, "required": ["assessment_id"], "properties": { "assessment_id": { "type": "string" } } }`
- **Output:**
  ```json
  {
    "assessment_id": "asmt_8812",
    "verification_id": "ver_904",
    "revision": 2,
    "status": "verifying",
    "poll_interval_sec": 2
  }
  ```

### Tool 4: `get_assessment_status`
Polled until `status` is `"verified"` or `"failed"`.
- **Input Schema:** `{ "type": "object", "additionalProperties": false, "required": ["assessment_id"], "properties": { "assessment_id": { "type": "string" } } }`
- **Output (`verifying`):**
  ```json
  {
    "assessment_id": "asmt_8812",
    "title": "Idempotent Payment Processing API",
    "revision": 2,
    "status": "verifying",
    "verification_id": "ver_904",
    "current_gate": "SETUP_OR_DOCKER_GATE",
    "checks": null,
    "failed_gate": null,
    "error_code": null,
    "errors": [],
    "logs_tail": null,
    "preview_url": "http://127.0.0.1:8787/assessments/asmt_8812/preview",
    "dashboard_lock_url": "http://127.0.0.1:8787/assessments/asmt_8812/preview",
    "locked_upload_id": null
  }
  ```
- **Output (`verified`):**
  ```json
  {
    "assessment_id": "asmt_8812",
    "title": "Idempotent Payment Processing API",
    "revision": 2,
    "status": "verified",
    "verification_id": "ver_904",
    "current_gate": "DONE",
    "checks": {
      "hygiene_gate_passed": true,
      "manifest_gate_passed": true,
      "docker_build_passed": true,
      "setup_passed": true,
      "test_execution_valid": true,
      "docker_mode": "docker",
      "expected_starter_outcome": "fail",
      "actual_starter_outcome": "fail",
      "tests_summary": "1 passed, 4 failed in 1.18s",
      "reference_solution_checked": true,
      "reference_solution_passed": true,
      "reference_tests_summary": "5 passed in 1.12s",
      "locked_test_files": ["tests/test_idempotency.py"],
      "stripped_evaluator_files": ["evaluation.md", "solution/"],
      "candidate_bundle_uri": "local-s3://asmt_8812/uploads/upl_3019/candidate_bundle.tar.gz"
    },
    "failed_gate": null,
    "error_code": null,
    "errors": [],
    "logs_tail": "...",
    "preview_url": "http://127.0.0.1:8787/assessments/asmt_8812/preview",
    "dashboard_lock_url": "http://127.0.0.1:8787/assessments/asmt_8812/preview",
    "locked_upload_id": null
  }
  ```
- **Output (`failed`):**
  ```json
  {
    "assessment_id": "asmt_8812",
    "title": "Idempotent Payment Processing API",
    "revision": 2,
    "status": "failed",
    "verification_id": "ver_904",
    "current_gate": "SETUP_OR_DOCKER_GATE",
    "checks": {
      "hygiene_gate_passed": true,
      "manifest_gate_passed": true,
      "docker_build_passed": true,
      "setup_passed": false,
      "test_execution_valid": false
    },
    "failed_gate": "SETUP_OR_DOCKER_GATE",
    "error_code": "SETUP_FAILED",
    "errors": ["setup_command exited with code 1"],
    "logs_tail": "ERROR: No matching distribution found for acme-internal-sdk==1.2.0",
    "preview_url": "http://127.0.0.1:8787/assessments/asmt_8812/preview",
    "dashboard_lock_url": "http://127.0.0.1:8787/assessments/asmt_8812/preview",
    "locked_upload_id": null
  }
  ```
- **Output (`locked_published`):** Same schema with `"status": "locked_published"` and `"locked_upload_id": "upl_3019"`.
- **Gate & Error Codes:** `failed_gate` is one of `HYGIENE_GATE | MANIFEST_GATE | SETUP_OR_DOCKER_GATE | TEST_GATE`. `error_code` includes `SIZE_LIMIT_EXCEEDED`, `PATH_TRAVERSAL_DETECTED`, `SYMLINK_NOT_ALLOWED`, `FORBIDDEN_FILE_PRESENT`, `MISSING_REQUIRED_FILE`, `INVALID_MANIFEST`, `DOCKER_BUILD_FAILED`, `DOCKER_PULL_FAILED`, `SETUP_FAILED`, `SETUP_TIMEOUT`, `TEST_TIMEOUT`, `TEST_RUNNER_NOT_FOUND`, `TEST_HARNESS_ERROR`, `UNEXPECTED_STARTER_PASS`, `STARTER_TESTS_FAILED`, `REFERENCE_SOLUTION_FAILED`, `VERIFICATION_SUPERSEDED`, `WORKER_LEASE_EXPIRED`.

---

## 5. Backend REST API & Dedicated Runner Execution

### REST Endpoints
| Method & Path | Purpose |
| :--- | :--- |
| `GET /health` | Healthcheck (`200 { "status": "ok" }`). |
| `GET /v1/assessments/spec` | Returns `contracts/spec.json` payload. |
| `GET /v1/assessments` | Lists assessments for the authenticated org. |
| `POST /v1/assessments/uploads/init` | Checks `sha256` (returns `no_changes_detected` if unchanged); otherwise creates `upload_id` keyed under `{assessment_id}/uploads/{upload_id}/archive.{ext}` and returns `upload_url`. |
| `PUT /v1/storage/upload/{upload_id}` | Local object-store PUT endpoint accepting archive bytes (`<= 50 MiB`). |
| `POST /v1/assessments/uploads/{upload_id}/complete` | Requires `status == 'uploading'`, verifies `sha256`, promotes `revision`, supersedes older `queued`/`verifying` jobs. |
| `POST /v1/assessments/{id}/verify` | Enqueues verification job (`202 Accepted`, `poll_interval_sec: 2`) and supersedes older jobs. |
| `GET /v1/assessments/{id}/status` | Returns status payload, checks, and preview URL. |
| `POST /v1/assessments/{id}/lock` | Irreversibly transitions `verified` → `locked_published` (`409` otherwise). |
| `GET /`, `GET /assessments/{id}/preview`, `POST /dashboard/upload-zip`, `POST /dashboard/assessments/{id}/lock` | Local HTML Hiring Manager Dashboard and `.zip` fallback UI. |

### How the Dedicated Runner Server Executes Verification
1. **Pull and Extract (`HYGIENE_GATE`):** Downloads `s3_archive_uri` into an isolated temporary folder; extracts `.tar.gz` or `.zip` while rejecting traversal (`..`), symlinks/hardlinks, `> 50 MiB` compressed, `> 250 MiB` uncompressed, `> 5,000` files, `> 5 MiB` file, forbidden directories, and secret patterns.
2. **Validate Structure (`MANIFEST_GATE`):** Verifies `openround.json`, `README.md`, `evaluation.md`, and `locked_test_files` using `openround_core.contracts`.
3. **Prepare Environment & Starter Check (`SETUP_OR_DOCKER_GATE`):** In `docker` mode (or explicit `local` / local-dev `auto` fallback), builds `docker.dockerfile` (build context = assessment root) or inspects/pulls `docker.image` with `--cap-drop=ALL`, `--security-opt=no-new-privileges`, `--memory=2g`, `--cpus=2`, `--pids-limit=256`. Runs `setup_command` via `sh -c` in `/workspace` (exiting `0`), locks `locked_test_files` (`chown 0:0`, `chmod 444`), disconnects `bridge` network, and runs `test_command` as UID `1000:1000` under `timeout_sec`.
4. **Solvability Proof & Candidate Bundle (`TEST_GATE`):** Verifies starter outcome matches `expected_starter_outcome` (rejecting runner-not-found and harness/import/syntax errors). If `reference_solution_dir` is set, overlays `<root>/<reference_solution_dir>/*` onto a clean workspace copy (reusing any built Docker image tag), locks `locked_test_files`, runs `setup_command` + `test_command`, and requires exit code `0` (`REFERENCE_SOLUTION_FAILED` otherwise). Finally, packs `candidate_bundle.tar.gz` (excluding `evaluation.md` and `reference_solution_dir`) into storage.
