# OpenRound Assessment Creation — MCP Server, S3 Upload & Runner Verification Spec

> **Core Idea:** OpenRound runs **zero authoring LLMs** on its backend. Hiring managers use their own IDE agent (Cursor, Claude Code, OpenCode, Antigravity) with a **Bearer Token** connected to OpenRound’s **MCP Server**—or upload a `.zip` in the Web Dashboard.  
> Every upload stores the clean archive in **S3** (`upload_id`), and a **Dedicated Runner Server** pulls that archive from S3 into a local folder, builds/loads the Docker environment, and executes the assessment’s commands on top of it.

---

## 1. End-to-End Architecture

```mermaid
flowchart LR
    DEV["Hiring Manager + IDE Agent"] -->|"STDIO MCP + Bearer Token"| MCP["@openround/mcp (4 Tools)"]
    WEB["Web Dashboard (.zip Upload)"] -->|"Same Backend API"| API["OpenRound Control Plane API"]
    MCP -->|"1. Strip .git/.env/caches + Check sha256"| API

    API -->|"2. Presigned S3 Upload (upload_id)"| S3[("S3: Archive Storage")]
    API -->|"3. Enqueue Verify Job"| RUN["Dedicated Runner Server"]
    S3 -->|"4. Pull Archive Into Runner Local Folder"| RUN
    RUN -->|"5. Run Docker Image + Commands <= Timeout"| DB[("Postgres Status Store")]
    MCP -->|"6. Poll get_assessment_status"| API
    WEB -->|"7. Final Lock in Dashboard"| LIVE["locked_published"]
```

---

## 2. Minimal `openround.json` Schema (Docker + Commands Only)

Every assessment folder contains `openround.json`, `README.md`, and `evaluation.md`. The runner does not need complex orchestration configs—just the Docker base/Dockerfile and the commands to run on top of it.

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
    "time_limit_minutes": { "type": "integer", "minimum": 15, "maximum": 240 },
    "tags": {
      "type": "array",
      "minItems": 1,
      "maxItems": 12,
      "items": { "type": "string", "minLength": 1, "maxLength": 40 }
    },
    "docker": {
      "type": "object",
      "additionalProperties": false,
      "description": "Specify either a prebuilt image name OR a relative Dockerfile path inside the folder.",
      "oneOf": [
        { "required": ["image"] },
        { "required": ["dockerfile"] }
      ],
      "properties": {
        "image": { "type": "string", "minLength": 1 },
        "dockerfile": { "type": "string", "minLength": 1 }
      }
    },
    "setup_command": { "type": "string", "minLength": 1, "maxLength": 500 },
    "run_command": { "type": "string", "maxLength": 500 },
    "test_command": { "type": "string", "minLength": 1, "maxLength": 500 },
    "locked_test_files": {
      "type": "array",
      "minItems": 1,
      "items": { "type": "string", "minLength": 1 }
    },
    "expected_starter_outcome": { "type": "string", "enum": ["fail", "pass"] },
    "reference_solution_dir": {
      "type": "string",
      "minLength": 1,
      "description": "Optional relative folder containing reference solution files to prove solvability; stripped from candidate bundle."
    },
    "timeout_sec": { "type": "integer", "minimum": 10, "maximum": 300 }
  }
}
```

See [example_assessment/openround.json](./example_assessment/openround.json), [example_assessment/README.md](./example_assessment/README.md), and [example_assessment/evaluation.md](./example_assessment/evaluation.md).

---

## 3. Ignore Rules & Size Caps

Before packaging, `push_assessment_folder` automatically strips:
- **Directories:** `.git/`, `.hg/`, `.svn/`, `node_modules/`, `.venv/`, `venv/`, `__pycache__/`, `.pytest_cache/`, `.mypy_cache/`, `.ruff_cache/`, `dist/`, `build/`, `target/`, `.next/`, `.turbo/`, `coverage/`
- **Secrets:** `.env`, `.env.local`, `.env.development`, `.env.production`, `.env.test`, `*.pem`, `*.key`, `id_rsa`, `id_ed25519`
- Also respects `.gitignore` and `.openroundignore`.

**Hard Caps:** `<= 50 MB` compressed archive, `<= 5,000` files, `<= 5 MB` per file, `timeout_sec <= 300s`.

---

## 4. MCP Tools Specification (4 Core Tools)

**Auth:** `Authorization: Bearer <OPENROUND_API_TOKEN>`  
**Setup:** Local STDIO MCP (`npx -y @openround/mcp`) reads `folder_path`, computes `sha256`, uploads directly to S3 via presigned URL (`upload_id`), and calls the Control Plane API.

### Agent Authoring Context & Scoping Rule (`initialize.instructions` + `get_assessment_spec`)
When `initialize` or `get_assessment_spec` returns, the external IDE agent follows a **gap-only scoping rule**:
1. **Infer repo mechanics automatically** (`docker`, `setup_command`, `test_command`, `run_command`, `locked_test_files`, `tags`) by inspecting the local folder—do not ask the user for these.
2. **Ask only for missing intent context** (for example: *"What complexity/difficulty (`easy`/`medium`/`hard`) do you want for this assessment?"*, specific focus areas, or whether to include `reference_solution_dir`). If the user already supplied those details or asked for defaults, proceed directly to building and pushing.
3. **Default difficulty calibration:** `easy` = `45 min`, `medium` = `90 min`, `hard` = `150 min`.

### Tool 1: `get_assessment_spec`
- **Input:** `{}`
- **Output:** Returns `required_files` (`["openround.json", "README.md", "evaluation.md"]`), `limits`, `authoring_guidelines`, `difficulty_calibration`, the `manifest_schema` above, and `readme_markdown` / `evaluation_markdown` starter templates.

### Tool 2: `push_assessment_folder`
Packages the local filtered folder, checks `sha256` against the current revision of `assessment_id` (to skip duplicate no-op pushes), creates `upload_id`, streams `.tar.gz` to **S3**, and commits `revision = N + 1`.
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
    "sha256": "e3b0c44298fc1c149afbf4c8996fb924",
    "s3_archive_uri": "s3://openround-assessments/asmt_8812/rev_2/archive.tar.gz",
    "files_uploaded": 9,
    "compressed_size_bytes": 14820,
    "stripped_paths": [".git/", ".env", "__pycache__/"],
    "next_step": "Call verify_assessment with assessment_id='asmt_8812'."
  }
  ```
- **Output (`no_changes_detected`):** Returned when `sha256` matches the latest uploaded revision—skips S3 upload and avoids redundant verification.
  ```json
  {
    "assessment_id": "asmt_8812",
    "revision": 2,
    "status": "no_changes_detected",
    "sha256": "e3b0c44298fc1c149afbf4c8996fb924",
    "current_verification_status": "verified"
  }
  ```
- **Output (`upload_failed` / Validation Error):** Prior verified revisions remain untouched. Error codes: `UNAUTHORIZED`, `INVALID_FOLDER_PATH`, `EMPTY_FOLDER`, `MISSING_REQUIRED_FILE`, `INVALID_MANIFEST`, `SINGLE_FILE_TOO_LARGE`, `FILE_COUNT_EXCEEDED`, `SIZE_LIMIT_EXCEEDED`, `UPLOAD_TIMEOUT`, `ASSESSMENT_LOCKED`.

### Tool 3: `verify_assessment`
Enqueues verification on the **Dedicated Runner Server** (superseding any older in-flight verification job for prior revisions).
- **Input:** `{ "assessment_id": "asmt_8812" }`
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
- **Input:** `{ "assessment_id": "asmt_8812" }`
- **Output (`verified`):**
  ```json
  {
    "assessment_id": "asmt_8812",
    "revision": 2,
    "verification_id": "ver_904",
    "status": "verified",
    "checks": {
      "hygiene_gate_passed": true,
      "manifest_gate_passed": true,
      "docker_build_passed": true,
      "setup_passed": true,
      "test_execution_valid": true,
      "expected_starter_outcome": "fail",
      "actual_starter_outcome": "fail",
      "tests_summary": "1 passed, 4 failed in 1.18s",
      "reference_solution_checked": true,
      "reference_solution_passed": true,
      "reference_tests_summary": "5 passed in 1.12s",
      "locked_test_files": ["tests/test_idempotency.py"],
      "stripped_evaluator_files": ["evaluation.md", "solution/"]
    },
    "preview_url": "https://app.openround.ai/assessments/asmt_8812/preview",
    "dashboard_lock_url": "https://app.openround.ai/assessments/asmt_8812/preview"
  }
  ```
- **Output (`failed`):**
  ```json
  {
    "assessment_id": "asmt_8812",
    "revision": 2,
    "verification_id": "ver_904",
    "status": "failed",
    "failed_gate": "SETUP_OR_DOCKER_GATE",
    "error_code": "SETUP_FAILED",
    "errors": ["setup_command exited with code 1"],
    "logs_tail": "ERROR: No matching distribution found for acme-internal-sdk==1.2.0"
  }
  ```

---

## 5. Backend REST API & Dedicated Runner Execution

### REST Endpoints (Shared by MCP & Web `.zip` Upload)
| Method & Path | Purpose |
| :--- | :--- |
| `GET /v1/assessments/spec` | Returns `openround.json` schema, limits, and markdown templates. |
| `POST /v1/assessments/uploads/init` | Checks `sha256` (returns `no_changes_detected` if unchanged); otherwise creates/reuses `assessment_id`, creates `upload_id` (`status: uploading`), and returns a 10-min **presigned S3 PUT URL**. |
| `POST /v1/assessments/uploads/{upload_id}/complete` | Verifies S3 object existence & `sha256`, marks `upload_id = uploaded`, promotes `revision = N + 1` (superseding any older running verification). |
| `POST /v1/assessments/{id}/verify` | Dispatches job to **Dedicated Runner Server** (`status: verifying`). |
| `GET /v1/assessments/{id}/status` | Returns latest upload/verification status, runner logs, and `preview_url`. |
| `POST /v1/assessments/{id}/lock` | Web Dashboard Final Lock button (`verified` → `locked_published`). |

### How the Dedicated Runner Server Executes Verification
1. **Pull from S3 to Local Runner Folder:** Downloads `s3_archive_uri` into an isolated temp workspace directory on the runner host and extracts safely (rejecting path traversal & symlinks escaping root).
2. **Validate Structure:** Checks `openround.json`, `README.md`, `evaluation.md`, and `locked_test_files`.
3. **Load/Build Docker Environment:** Pulls `docker.image` or runs `docker build -f docker.dockerfile` inside the runner.
4. **Run Commands Inside Container (<= `timeout_sec`):**
   - Runs `setup_command` (must exit `0`).
   - Marks `locked_test_files` read-only (`eval` UID, `chmod 444`).
   - Runs `test_command` as `candidate` UID and verifies exit code matches `expected_starter_outcome` (`fail` or `pass`) without timing out.
   - Strips `evaluation.md` (and `reference_solution_dir` if present) from the packaged candidate workspace (`candidate_bundle.tar.gz`).
   - If `reference_solution_dir` is set, overlays it onto a clean workspace copy with `locked_test_files` still locked and verifies `test_command` exits `0` (`REFERENCE_SOLUTION_FAILED` otherwise).
