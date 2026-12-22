# OpenRound Custom Assessments — End-to-End Flows & Input/Output Specs

> Companion document to [openround_custom_assessment_spec.md](./openround_custom_assessment_spec.md).  
> Organized strictly by **Flow → General Idea → Input Spec → Output Spec → Failure/Edge-Case Outputs**.

---

## System Flow Map

```mermaid
flowchart LR
    F1["Flow 1: Ingestion & Sanitization"] --> F2["Flow 2A: AI Recon & Two-Agent Scoping"]
    F1 --> F2B["Flow 2B: Manual File-Lock & Direct Edit"]
    F2 --> F3["Flow 3: Preflight & Cost/Runtime Gate"]
    F2B --> F3
    F3 --> F4["Flow 4: Assessment Build & Revision Loop"]
    F4 -->|"User feedback / change"| F4
    F4 --> F5["Flow 5: Author Dry-Run & Golden Snapshot"]
    F5 --> F6["Flow 6: Candidate Pre-Warm & Sandbox Execution"]
    F6 --> F7["Flow 7: Immutable Grading & Dual Scorecard"]
```

---

## Flow 1: Multi-Input Ingestion & Sanitization

### General Idea
Accept **any** starting asset from the Hiring Manager—a GitHub repo, local folder, zip, Google Drive PDF, or raw text idea. Normalize it into an **immutable, sanitized raw bundle in S3** so:
1. `.git` history and `.env` secrets are **never** carried forward into builds or candidate sandboxes.
2. Code-first inputs with missing/empty folders fail immediately before wasting agent tokens.
3. Document/idea inputs bypass empty-code errors and enter scaffold mode.

### Input Spec
```json
{
  "ingestionRequestId": "ing_req_01",
  "authorId": "usr_hm_42",
  "inputCategory": "code_repo",
  "sourceType": "github | local_folder | zip_upload | pdf_doc | gdrive | idea_prompt",
  "uriOrPath": "https://github.com/acme/payments-service",
  "branchOrRef": "main",
  "authContext": {
    "oauthTokenRef": "vault://tokens/github/usr_hm_42"
  }
}
```

### Output Spec (Success)
```json
{
  "valid": true,
  "ingestionId": "ing_9001",
  "inputCategory": "code_repo",
  "s3RawUri": "s3://openround-raw/ing_9001/sanitized_bundle.tar.gz",
  "sanitization": {
    "gitDirRemoved": true,
    "envFilesRemoved": [".env", ".env.local"],
    "secretsRedacted": ["config/dev.yml:14"]
  },
  "fileCount": 48,
  "sizeBytes": 1240512,
  "extractedDocSummary": null
}
```

### Failure Output Spec
| Condition | Error Code | Output Payload to UI (`UserAgent`) |
| :--- | :--- | :--- |
| Path/URL does not exist or is unreadable | `INVALID_SOURCE` | `{ "valid": false, "errorCode": "INVALID_SOURCE", "userMessage": "No valid folder or source found to start with. Check the path or permissions." }` |
| Code-first folder has 0 source files | `EMPTY_REPOSITORY` | `{ "valid": false, "errorCode": "EMPTY_REPOSITORY", "userMessage": "This folder has no source files to build from. Upload code or switch to Idea/PDF mode." }` |
| Scanned/corrupt PDF or Drive access denied | `UNREADABLE_DOC` | `{ "valid": false, "errorCode": "UNREADABLE_DOC", "userMessage": "Could not extract text from this document. Check Drive sharing or upload a readable PDF." }` |

---

## Flow 2: Recon & Two-Agent Scoping (`RepoAgent` ↔ `UserAgent`)

### General Idea
Eliminate UI lag and generic questioning by running a fast **Recon Pass** first (`RepoAgent` inspects file tree, language, existing tests, or PDF requirements and hands a structured summary to `UserAgent`). `UserAgent` then conducts a short, context-rich conversation with the Hiring Manager to lock in **evaluation criteria**, **test selection**, **time limit**, **network policy**, and **explicit cost/token/GPU caps** visible in the UI. Every discussion is logged in an audit table.

### Input Spec
```json
{
  "assessmentId": "asmt_771",
  "authorId": "usr_hm_42",
  "ingestion": {
    "ingestionId": "ing_9001",
    "s3RawUri": "s3://openround-raw/ing_9001/sanitized_bundle.tar.gz",
    "inputCategory": "code_repo"
  },
  "userPrompt": "Test senior backend candidates on idempotent retry handling. Keep GPU off and cap AI spend."
}
```

### Recon Handoff (`RepoAgent` → `UserAgent`)
```json
{
  "detectedStack": ["python3.11", "fastapi", "pytest"],
  "discoveredTestFiles": ["tests/test_payments.py", "tests/test_webhooks.py"],
  "suggestedProblemModes": ["new_feature", "bug_injection", "existing_tests"],
  "suspectedBlockers": ["Requires REDIS_URL or local mock", "Private package acme-auth in requirements.txt"]
}
```

### Output Spec (`AssessmentSpec` + UI Cost Preview + Audit Record)
```json
{
  "assessmentId": "asmt_771",
  "specVersion": 1,
  "auditRecord": {
    "authorId": "usr_hm_42",
    "sourceUri": "https://github.com/acme/payments-service",
    "discussionTranscriptRef": "db://discussions/asmt_771_v1"
  },
  "problemMode": "new_feature",
  "problemGoal": "Add idempotency-key support to POST /v1/charge under concurrent retries.",
  "selectedExistingTests": ["tests/test_payments.py"],
  "customTestInstructions": ["Add concurrency retry test verifying single charge on duplicate keys"],
  "evaluationCriteria": [
    { "name": "Functional & Edge-Case Tests", "weight": 0.60, "type": "deterministic_tests" },
    { "name": "Prompt Quality, Steering & Diff Cleanliness", "weight": 0.40, "type": "ai_process_and_diff" }
  ],
  "timeLimitMinutes": 90,
  "computeAndCostBudget": {
    "computeProfile": "cpu_high",
    "gpuEnabled": false,
    "maxSessionCostUsd": 2.50,
    "maxAgentTokens": 400000,
    "estimatedPerCandidateUsd": 1.15
  },
  "networkPolicy": {
    "mode": "allowlist",
    "allowedDomains": ["pypi.org", "docs.python.org"],
    "allowAgentWebSearch": false
  }
}
```

---

## Flow 2B: Manual File-Lock & Direct Verification Mode

### General Idea
Give technical hiring managers a **zero-AI, hands-on path** (or hybrid override on top of an AI draft). After Flow 1 ingests the repo (stripped of `.git` and `.env`), the Hiring Manager opens the repository directly in the studio IDE/file tree, **clicks specific files to lock them as non-editable test files**, makes manual starter/bug edits in the source code, runs the test suite live to confirm everything works as intended, and clicks **Submit & Mark Ready**—bypassing `RepoAgent` generation while producing the exact same `AssessmentBuild` for Snapshot baking and candidate grading.

### Input Spec
```json
{
  "assessmentId": "asmt_771",
  "authoringMode": "manual",
  "authorId": "usr_hm_42",
  "s3RawUri": "s3://openround-raw/ing_9001/sanitized_bundle.tar.gz",
  "lockedTestPaths": ["tests/test_payments.py", "tests/test_idempotency.py"],
  "manualEditsPatchUri": "s3://openround-drafts/asmt_771/manual_changes.patch",
  "testCommand": "pytest -q",
  "runCommand": "uvicorn app.main:app --port 8000",
  "evaluationCriteria": [
    { "name": "Locked Test Suite", "weight": 0.70, "type": "deterministic_tests" },
    { "name": "Prompts, Time & Diff Cleanliness", "weight": 0.30, "type": "ai_process_and_diff" }
  ]
}
```

### Output Spec (Live Test Run & Manual Submit)
```json
{
  "assessmentId": "asmt_771",
  "buildId": "bld_asmt_771_manual_rev_1",
  "status": "READY_FOR_PUBLISH",
  "lockedTestPaths": ["tests/test_payments.py", "tests/test_idempotency.py"],
  "authorTestVerification": {
    "testCommand": "pytest -q",
    "passed": 5,
    "total": 5,
    "durationSec": 6.4,
    "verifiedByAuthor": true
  },
  "nextStep": "Bake Golden Snapshot (Flow 5)"
}
```

### Failure Output Spec
- **No test files locked & no test command provided:** `{ "valid": false, "errorCode": "NO_TESTS_LOCKED", "userMessage": "Select and lock at least one test file (or switch to AI-Assisted mode to generate tests) before submitting." }`
- **Manual test run fails unexpectedly when verifying solution:** Returns full stdout/stderr logs in the IDE terminal and keeps `status = "DRAFT_NEEDS_FIX"` until tests pass (or author explicitly marks as *starter-failing* baseline).

---

## Flow 3: Preflight, Private-Dep Handling & Fast-Loop Budget Gate

### General Idea
Before baking an assessment or letting candidates near it, `RepoAgent` spins up an isolated build/test check against the raw snapshot. It verifies:
1. All dependencies resolve (catching **private packages / private repos / missing DBs**).
2. Test cases actually exist (or are being generated) and fail/pass cleanly within the **runtime budget SLA** (so a 40-minute ML training loop is caught early and downsampled).
3. Estimated compute/token cost stays within the UI cap set in Flow 2.

If a blocker occurs, `RepoAgent` reports `"not yet completed"` with exact remediation options back to `UserAgent`.

### Input Spec
```json
{
  "assessmentId": "asmt_771",
  "specVersion": 1,
  "s3RawUri": "s3://openround-raw/ing_9001/sanitized_bundle.tar.gz",
  "runtimeBudgetSlaSec": 180,
  "computeProfile": "cpu_high"
}
```

### Output Spec (Pass)
```json
{
  "feasible": true,
  "status": "PREFLIGHT_PASSED",
  "runtimeSpec": {
    "language": "python",
    "runtimeVersion": "3.11",
    "setupCommand": "pip install -r requirements.txt",
    "runCommand": "uvicorn app.main:app --port 8000",
    "testCommand": "pytest -q",
    "testPaths": ["tests/test_payments.py", "tests/test_idempotency.py"],
    "timeoutSeconds": 180
  },
  "measuredInstallSec": 22,
  "measuredTestRuntimeSec": 8,
  "recommendedCompute": "cpu_high"
}
```

### Blocked / Incomplete Output Spec (`RepoAgent` → `UserAgent`)
```json
{
  "feasible": false,
  "status": "NOT_COMPLETED_ACTION_REQUIRED",
  "blockers": [
    {
      "code": "PRIVATE_DEPENDENCY_REQUIRED",
      "detail": "pip failed fetching private repo git+https://github.com/acme/acme-auth.git",
      "resolutionOptions": ["provide_read_only_deploy_token", "mock_dependency_interface", "vendor_wheel_file"]
    },
    {
      "code": "MISSING_EXTERNAL_SERVICE",
      "detail": "REDIS_URL not configured during test run",
      "resolutionOptions": ["attach_redis_sidecar", "replace_with_fakeredis"]
    }
  ]
}
```
*(Other blocker codes: `NO_TESTS_FOUND`, `RUNTIME_BUDGET_EXCEEDED`, `COST_LIMIT_EXCEEDED`.)*

---

## Flow 4: Assessment Build, Mid-Flight Revision & Reset (`ConversionTask`)

### General Idea
`RepoAgent` compiles the `AssessmentSpec` + `PreflightReport` into a complete, versioned **`AssessmentBuild` (`rev_N`)** in S3—containing the candidate starter code (no `.git`), **non-editable test files**, `README.md`, `runtime_config.json` (so both candidate AI agents and the grading runner know exact Python/Java/Go test/run commands), and `evaluation_criteria.json`.  
If the Hiring Manager says *"Change the test case"* mid-run or during review, `UserAgent` increments `specVersion`, **supersedes** the old `ConversionTask`, and `RepoAgent` calls `resetWorkspaceToRaw(s3RawUri)` when structural changes are needed so `rev_N+1` starts clean.

### Input Spec
```json
{
  "taskId": "task_882",
  "revision": 2,
  "supersedesTaskId": "task_881",
  "resetFromRaw": true,
  "assessmentSpecRef": "s3://openround-specs/asmt_771/spec_v2.json",
  "feedbackPrompt": "Remove the webhook test and add a test for concurrent duplicate idempotency keys."
}
```

### Output Spec (`AssessmentBuild` Artifact in `s3://openround-builds/asmt_771/rev_2/`)
```json
{
  "buildId": "bld_asmt_771_rev_2",
  "status": "READY_FOR_REVIEW",
  "artifacts": {
    "starterWorkspaceUri": "s3://openround-builds/asmt_771/rev_2/starter_workspace.tar.gz",
    "immutableTestsUri": "s3://openround-builds/asmt_771/rev_2/tests.tar.gz",
    "readmeUri": "s3://openround-builds/asmt_771/rev_2/README.md",
    "evaluationCriteriaUri": "s3://openround-builds/asmt_771/rev_2/evaluation_criteria.json",
    "runtimeConfigUri": "s3://openround-builds/asmt_771/rev_2/runtime_config.json"
  },
  "runtimeConfigPreview": {
    "language": "python",
    "setupCommand": "pip install -r requirements.txt",
    "runCommand": "uvicorn app.main:app --port 8000",
    "testCommand": "pytest -q",
    "dummyServices": {
      "composeFile": "services/docker-compose.dummy.yml",
      "services": ["postgres:16-seeded", "redis:7-alpine"],
      "seedCommand": "python scripts/seed_dummy_db.py"
    },
    "workspaceButtons": [
      { "id": "run_tests", "label": "Run Test Cases", "executes": "pytest -q" },
      { "id": "build_and_start_server", "label": "Build & Start Server (Dummy DB)", "executes": "setup + seed dummy DB + uvicorn app.main:app --port 8000" }
    ],
    "nonEditablePaths": ["tests/"],
    "criteriaMapping": [
      { "criterion": "Functional & Edge-Case Tests", "tests": ["tests/test_payments.py", "tests/test_idempotency.py"] }
    ]
  },
  "baselineVerification": {
    "starterTestsPassed": 2,
    "starterTestsTotal": 5,
    "referenceTestsPassed": 5,
    "referenceTestsTotal": 5,
    "referenceRuntimeSec": 7.4
  }
}
```

---

## Flow 5: Author Dry-Run & Golden Snapshot Baking

### General Idea
Before any candidate can be invited, the Hiring Manager clicks **Preview / Dry-Run**, launching the exact browser IDE + AI agent candidates will use—testing the UX, read-only test behavior, and AI speed firsthand. Clicking **Approve & Publish** builds and caches the **Golden Snapshot** (Docker/VM image + installed deps + cached ML weights + **pre-indexed repo symbol map** for fast AI turns) and hands the published assessment to the Recruiter dashboard.

### Input Spec
```json
{
  "assessmentId": "asmt_771",
  "approvedBuildId": "bld_asmt_771_rev_2",
  "authorId": "usr_hm_42",
  "dryRunCompleted": true
}
```

### Output Spec
```json
{
  "published": true,
  "assessmentId": "asmt_771",
  "goldenSnapshotId": "snap_ec2_asmt_771_v2",
  "repoIndexUri": "s3://openround-builds/asmt_771/rev_2/repo_symbol_index.json",
  "expectedCandidateBootSec": 6,
  "maxCostPerCandidateUsd": 2.50,
  "recruiterInviteEnabled": true
}
```

---

## Flow 6: Candidate Pre-Warm, Sandbox Execution & Persistence

### General Idea
When a Recruiter invites a candidate and the candidate opens Step 1 of onboarding, OpenRound asynchronously pre-warms a sandbox from `goldenSnapshotId` so launch takes `<10s`. Inside the sandbox:
- **Two-Button Action Bar:**
  - **Button 1 (`Run Test Cases`):** Runs `testCommand` against the locked test files and streams pass/fail output.
  - **Button 2 (`Build & Start Server`):** Runs build/setup, starts & seeds the **dummy database/mock sidecars**, and launches the app server (`runCommand`) with live healthcheck & preview URL.
- **No `.git`** exists; a **Workspace Sync Agent** saves file deltas every 30s to a **Server-Side Shadow Git**.
- Test files are **visible and runnable, but non-editable** (`chmod 444` / `eval` owner).
- Both the built-in IDE chat and terminal CLIs (**OpenCode**, etc.) route through the **Local Sandbox LLM Proxy** (`127.0.0.1:4099/v1`), enforcing token/cost budgets, network egress rules, and streaming prompt/tool/time telemetry—while speeding up turns using the pre-computed repo symbol index and tiered model routing.

### Input Spec (Session Launch)
```json
{
  "candidateSessionId": "sess_cand_5501",
  "assessmentId": "asmt_771",
  "goldenSnapshotId": "snap_ec2_asmt_771_v2",
  "candidateEmail": "alex@example.com",
  "budgetLimits": {
    "timeLimitMinutes": 90,
    "maxAgentTokens": 400000,
    "maxCostUsd": 2.50
  },
  "networkPolicy": {
    "mode": "allowlist",
    "allowedDomains": ["pypi.org", "docs.python.org"],
    "allowAgentWebSearch": false
  }
}
```

---

## Flow 2B: Manual File-Lock & Direct Verification Mode

### General Idea
Give technical hiring managers a **zero-AI, hands-on path** (or hybrid override on top of an AI draft). After Flow 1 ingests the repo (stripped of `.git` and `.env`), the Hiring Manager opens the repository directly in the studio IDE/file tree, **clicks specific files to lock them as non-editable test files**, makes manual starter/bug edits in the source code, runs the test suite live to confirm everything works as intended, and clicks **Submit & Mark Ready**—bypassing `RepoAgent` generation while producing the exact same `AssessmentBuild` for Snapshot baking and candidate grading.

### Input Spec
```json
{
  "assessmentId": "asmt_771",
  "authoringMode": "manual",
  "authorId": "usr_hm_42",
  "s3RawUri": "s3://openround-raw/ing_9001/sanitized_bundle.tar.gz",
  "lockedTestPaths": ["tests/test_payments.py", "tests/test_idempotency.py"],
  "manualEditsPatchUri": "s3://openround-drafts/asmt_771/manual_changes.patch",
  "testCommand": "pytest -q",
  "runCommand": "uvicorn app.main:app --port 8000",
  "evaluationCriteria": [
    { "name": "Locked Test Suite", "weight": 0.70, "type": "deterministic_tests" },
    { "name": "Prompts, Time & Diff Cleanliness", "weight": 0.30, "type": "ai_process_and_diff" }
  ]
}
```

### Output Spec (Live Test Run & Manual Submit)
```json
{
  "assessmentId": "asmt_771",
  "buildId": "bld_asmt_771_manual_rev_1",
  "status": "READY_FOR_PUBLISH",
  "lockedTestPaths": ["tests/test_payments.py", "tests/test_idempotency.py"],
  "authorTestVerification": {
    "testCommand": "pytest -q",
    "passed": 5,
    "total": 5,
    "durationSec": 6.4,
    "verifiedByAuthor": true
  },
  "nextStep": "Bake Golden Snapshot (Flow 5)"
}
```

### Failure Output Spec
- **No test files locked & no test command provided:** `{ "valid": false, "errorCode": "NO_TESTS_LOCKED", "userMessage": "Select and lock at least one test file (or switch to AI-Assisted mode to generate tests) before submitting." }`
- **Manual test run fails unexpectedly when verifying solution:** Returns full stdout/stderr logs in the IDE terminal and keeps `status = "DRAFT_NEEDS_FIX"` until tests pass (or author explicitly marks as *starter-failing* baseline).

### Output Spec (Live Telemetry & Final Submission Bundle)
```json
{
  "candidateSessionId": "sess_cand_5501",
  "status": "SUBMITTED",
  "shadowGitUri": "s3://openround-sessions/sess_cand_5501/shadow_repo.git",
  "finalCommitSha": "9f31c0a2",
  "telemetrySummary": {
    "elapsedSec": 3420,
    "activeCodingSec": 2610,
    "waitingOnAgentSec": 310,
    "testRunCount": 14,
    "timeToFirstTestRunSec": 240,
    "promptsCount": 19,
    "tokensUsed": 142800,
    "totalCostUsd": 0.94,
    "agentClientsUsed": ["opencode_cli", "openround_ui"]
  },
  "llmEventsStreamUri": "s3://openround-sessions/sess_cand_5501/llm_events.jsonl"
}
```

---

## Flow 7: Immutable Grading & Dual-Audience Scorecard

### General Idea
Never trust workspace test outputs blindly. On submission, OpenRound extracts the candidate's code diff from **Server-Side Shadow Git**, overlays it onto the **immutable tests** from `AssessmentBuild`, and runs `runtime_config.json`'s `testCommand` inside a clean grading container (flagging any tamper attempt if read-only test paths were touched). For non-deterministic AI/LLM outputs, deterministic invariants (schema/tool-call/latency checks) run first, followed by an LLM-as-judge rubric. Finally, the scorecard renders in **two views**: a 10-second **Recruiter Triage View** and a 2-minute **Technical Hiring Manager View**.

### Input Spec
```json
{
  "candidateSessionId": "sess_cand_5501",
  "assessmentBuildRef": "bld_asmt_771_rev_2",
  "shadowGitUri": "s3://openround-sessions/sess_cand_5501/shadow_repo.git",
  "finalCommitSha": "9f31c0a2",
  "llmEventsStreamUri": "s3://openround-sessions/sess_cand_5501/llm_events.jsonl",
  "evaluationCriteriaUri": "s3://openround-builds/asmt_771/rev_2/evaluation_criteria.json"
}
```

### Output Spec (Dual-Audience `EvaluationScorecard`)
```json
{
  "candidateSessionId": "sess_cand_5501",
  "recruiterSummary": {
    "verdict": "STRONG_PASS",
    "overallScore": 88,
    "testsPassed": "5/5",
    "timeTakenMinutes": 57,
    "costIncurredUsd": 0.94,
    "oneLineTakeaway": "Passed all concurrency tests cleanly in 57m with focused prompts and minimal code churn."
  },
  "hiringManagerDeepDive": {
    "tamperAttemptDetected": false,
    "diffStats": { "filesChanged": 3, "linesAdded": 74, "linesRemoved": 12 },
    "criteriaScores": [
      {
        "criterion": "Functional & Edge-Case Tests",
        "score": 100,
        "evidence": ["pytest -q passed 5/5 in 6.8s on immutable test commit"]
      },
      {
        "criterion": "Prompt Quality, Steering & Diff Cleanliness",
        "score": 76,
        "evidence": [
          "Prompt #4 framed race-condition invariant explicitly before editing",
          "Prompt #11 caught agent hallucinating non-atomic Redis check and redirected to Lua/SETNX"
        ]
      }
    ],
    "highlightedPromptsRef": ["evt_04", "evt_11"],
    "shadowGitReplayUrl": "https://app.openround.ai/reviews/sess_cand_5501/replay"
  }
}
```
