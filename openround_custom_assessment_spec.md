# OpenRound — Custom Assessment Creation: Architecture & Interface Specification

> **Purpose:** End-to-end Product UX and System Architecture specification for adding zero-friction, user-created assessments to **OpenRound**, designed around a two-phase AI lifecycle (**Phase 1: Authoring & Verification**, **Phase 2: Candidate Assessment & Evaluation**).

---

## 0. Product Strategy, Personas, Form Factor & Entry Workflows

### 0.1 Target Personas (Who Uses What)
| Persona | Needs & Technical Depth | Product Surface |
| :--- | :--- | :--- |
| **Technical Hiring Manager / Senior Engineer (Primary Author)** | Wants to turn a real internal problem, GitHub repo, Google Drive PDF, or rough idea into a rigorous 60–120 min assessment in minutes—and understand the deep technical scorecard afterward. | **Assessment Authoring Studio** (conversational scoping, test review, dry-run sandbox, criteria tuning, technical scorecard). |
| **Recruiter / Talent Ops (Operational User)** | Needs to send assessment links, track candidate completion/status, and share results with the hiring panel without touching code or Docker configs. | **OpenRound Dashboard / Candidate Ops** (one-click select published assessment, add/invite candidates, status tracking, executive summary). |

### 0.2 Form Factor Decision: Why Web-First Standalone Studio (+ Optional Local CLI)?
| Form Factor Option | Pros | Cons | Verdict |
| :--- | :--- | :--- | :--- |
| **Web-First Standalone Studio** | Zero install for Hiring Managers & Recruiters; native OAuth to **GitHub & Google Drive / PDF upload**; seamless handoff into browser `code-server` for Dry-Run preview; unified invite/scoring dashboard. | Local private folders require zip upload or a lightweight bridge. | **Primary Choice** (pair with lightweight `openround push` CLI for local folders). |
| **Desktop Electron / Native App** | Direct local filesystem access. | Heavy install friction for busy engineers & recruiters; harder multi-user sharing and browser sandbox parity. | **Reject as primary** (overkill). |
| **VS Code Extension Only** | Lives inside an engineer's editor. | Terrible fit when starting from a **PDF, Google Drive doc, or prompt**, excludes recruiters, and requires local Docker/runtime setup. | **Reject as primary** (optional power-user companion later). |

### 0.3 Multi-Input Authoring Workflows (Start From Anything)
The studio supports four frictionless entry paths that all converge into the same `UserAgent` ↔ `RepoAgent` pipeline:
1. **Code-First (`GitHub` / `Local Folder` / `Zip`)**: Ingest existing codebase → strip `.git` → discover existing tests or inject a feature/bug → validate runtime SLA.
2. **Document-First (`PDF` / `Google Drive` / `PRD` / `Postmortem`)**: Extract requirements, domain context, and edge cases from the doc → `RepoAgent` scaffolds a realistic starter repo + synthetic fixture data + failing acceptance tests + `README.md` + `evaluation.md` rubric.
3. **Idea / Prompt-First (`"Test a backend engineer on idempotent webhooks"`)**: `UserAgent` conducts a 3-turn scoping chat (stack, seniority, failure modes) → `RepoAgent` builds from curated stack skeletons + tests.
4. **Template-Fork (`Assessment Library`)**: Clone an existing OpenRound task and modify its constraints, tests, or criteria via `UserAgent`.

### 0.4 Dual Creation Modes: AI-Assisted vs. Manual Direct Mode
Every ingested repository can be authored in either mode (or switched seamlessly between them):
- **AI-Assisted Mode (`UserAgent` ↔ `RepoAgent`):** Best for PDFs, ideas, or letting the AI discover/write tests, `README.md`, and criteria automatically.
- **Manual / Direct Editor Mode:** Best for hands-on hiring managers who already know what they want—open the ingested repo file tree, **click files to lock them as non-editable test files**, edit starter/buggy code directly, click **Run Tests** to verify pass/fail behavior, and click **Submit & Mark Ready** to freeze the `AssessmentBuild` and bake the Golden Snapshot.

---

## 1. High-Level System Architecture

```mermaid
flowchart TD
    subgraph P1["Phase 1: Authoring and Verification"]
        HM["Hiring Manager"] -->|"1. Connect Repo / Folder / Zip"| SP["RepoSourceProvider"]
        SP -->|"2. Strip .git + Scan Secrets"| S3Raw[("S3: Immutable Raw Snapshot")]
        HM <-->|"3. Conversational Intent & Test Selection"| UA["Agent 1: UserAgent (UI)"]
        UA <-->|"4. AssessmentSpec + Task Revisions"| RA["Agent 2: RepoAgent (Builder)"]
        S3Raw -->|"5. Hydrate / Reset From Scratch"| RA
        RA -->|"6. Feasibility + Runtime Budget"| PF["PreflightValidator"]
        RA -->|"7. Produce Reviewable Package"| S3Build[("S3: AssessmentBuild vN")]
        S3Build -->|"8. Launch Dry-Run Sandbox"| HM
        HM -->|"9. Approve & Bake"| GS[("Golden Snapshot + Repo Index")]
    end

    subgraph P2["Phase 2: Candidate Assessment & Grading"]
        CAN["Candidate"] -->|"10. Open Invite Onboarding (Steps 1-4)"| WP["Pre-Warm Provisioner"]
        GS -->|"11. Fast Boot (<10s)"| SB["EC2/VM Sandbox (No .git, Read-Only Tests)"]
        WP --> SB
        SB <-->|"12. Built-in Chat / OpenCode CLI"| LP["Local Sandbox LLM Proxy"]
        LP -->|"13. Prompts, Tools, Latency, Cost"| TEL[("Session Telemetry Stream")]
        SB -->|"14. 30s Incremental Deltas"| SYNC["Workspace Sync Agent"]
        SYNC --> SG[("Server-Side Shadow Git")]
        SB -->|"15. Submit"| EVAL["Immutable Grading Runner"]
        S3Build --> EVAL
        SG --> EVAL
        TEL --> EVAL
        EVAL --> REP["Evaluation Criteria Scorecard"]
    end
```

---

## 2. Two-Agent Authoring Workflow (`UserAgent` & `RepoAgent`)

Splitting authoring into **two distinct agents** eliminates UI lag while preserving clean revision and rollback semantics.

### 2.1 Roles & Responsibilities
| Component | Role | Execution Model | Key Responsibility |
| :--- | :--- | :--- | :--- |
| **`UserAgent` (Agent 1)** | UI-facing conversational partner | Low-latency, streaming, stateful | Talks to the hiring manager, presents discovered existing tests/modules, asks clarifying questions (problem mode, focus areas, time limit, network policy), and updates the canonical `AssessmentSpec`. |
| **`RepoAgent` (Agent 2)** | Background repo-to-assessment compiler | Asynchronous task worker | Pulls the `.git`-stripped raw snapshot from S3, discovers/generates test cases, enforces preflight & runtime budgets, builds `README.md` + `evaluation.md`, and outputs a versioned `AssessmentBuild` for review. |

### 2.2 Handling Mid-Flight Changes & "Start From Scratch" Reset
When the hiring manager says *"No, change the test case"*—either while `RepoAgent` is still running or during review:

1. **Workflow vs. Task Distinction:**
   - The overall creation session is a long-lived **Workflow** (`AssessmentCreationWorkflow`, tied to an `assessment_id` and `s3_raw_uri`).
   - Each run of `RepoAgent` is a versioned **Task** (`ConversionTask`, tied to `revision = N`).
2. **Updating the Current Task (Supersede + Re-Run):**
   - `UserAgent` updates the shared `AssessmentSpec` (`spec_version++`).
   - If `ConversionTask` (`revision = N`) is still `running`, the control plane sets `cancel_requested = true` and marks it `superseded` (aborting cleanly between steps).
   - A new task (`revision = N + 1`) is dispatched to `RepoAgent` with the updated `AssessmentSpec`.
3. **Why `RepoAgent` Must Have a `reset_workspace_to_raw` Tool:**
   - Because the **original `.git`-stripped repo is stored immutably in S3**, `RepoAgent` never mutates the source of truth.
   - If a test edit is localized (e.g., tweaking assertions in `tests/test_api.py`), `RepoAgent` can patch incrementally.
   - If the problem mode, starter state, or test strategy changes fundamentally, `RepoAgent` invokes `reset_workspace_to_raw(s3_raw_uri)` to wipe its working directory and re-hydrate cleanly from S3 in `< 1s`—preventing leftover broken edits from `revision N` from polluting `revision N + 1`.

```mermaid
stateDiagram-v2
    [*] --> IngestingRaw: "User provides Repo / Folder"
    IngestingRaw --> Discovering: "S3 Raw Snapshot Ready"
    Discovering --> Building: "UserAgent dispatches ConversionTask (rev N)"
    Building --> Building: "User changes mind -> Supersede rev N, reset_workspace_to_raw, start rev N+1"
    Building --> ReadyForReview: "Preflight Passed & Build Complete"
    ReadyForReview --> Building: "User requests test/spec change -> rev N+1"
    ReadyForReview --> DryRunActive: "Hiring Manager launches Preview Sandbox"
    DryRunActive --> ReadyForReview: "Needs tweak"
    DryRunActive --> Published: "Approve & Bake Golden Snapshot"
```

### 2.3 Exact Output of `RepoAgent` (`AssessmentBuild` Artifact)
Every completed `ConversionTask` writes a versioned, immutable package to S3 (`s3://openround-builds/{assessment_id}/rev_{N}/`):

- **`starter_workspace/`**: Clean editable candidate codebase (`.git` stripped, `.env` scrubbed).
- **`tests/` + `test_manifest.json`**: Visible, **locked (non-editable)** test files, exact language-specific test commands, criteria-to-test mapping, and measured baseline results (`starter_pass_rate = 0%`, `reference_pass_rate = 100%` when applicable).
- **`README.md`**: Problem brief, architecture context, setup/run commands, and candidate expectations.
- **`evaluation_criteria.json` / `evaluation.md`**: Hiring manager's weighted acceptance criteria, expected process signals, and optional AI-judge rubric.
- **`preflight_report.json`**: Input validity (`INVALID_SOURCE` / `EMPTY_REPOSITORY` / `NO_TESTS_FOUND`), detected language/runtime, dependency install time, CPU/GPU profile recommendation, external service dependencies, and measured test execution duration.
- **`runtime_config.json` + `services/` (Dummy DB & Server Setup)**: Machine- and agent-readable runtime spec—explicitly declaring `language`/`runtime` (`python`, `java`, `golang`, `typescript`, etc.), `setup_command`, `run_command` (server startup), `test_command`, **dummy database / seeded sidecar definition** (`docker-compose.services.yml` + seed script for Postgres/Redis/SQLite/mocks), `criteria_rules`, `runtime_budget_sec`, container/VM base spec (`Dockerfile` / `devcontainer.json`), network egress rules, and LLM token budget.

### 2.4 Workspace Two-Button Action Bar (Author Review & Candidate IDE)
Both the Authoring/Dry-Run IDE and Candidate Workspace expose two primary one-click actions powered directly by `runtime_config.json`:
1. **`Run Test Cases` Button:** Executes `test_command` against the locked test files in fast-loop mode and streams test pass/fail results.
2. **`Build & Start Server (with Dummy DB)` Button:** Runs `setup_command`, boots & seeds the local dummy database/sidecar services, starts the application server (`run_command`), and surfaces the live server logs + preview URL.

---

## 3. Core System Interfaces (Contracts to Implement)

### Interface 1: `RepoSourceProvider` (Pluggable Ingestion & Fail-Fast Guards)
Decouples how inputs (code repos, PDFs, Drive docs, or prompts) enter OpenRound from everything downstream, and fails fast on missing or empty inputs.
```typescript
type IngestionErrorCode =
  | "INVALID_SOURCE"     // Folder/URL/PDF does not exist or is unreadable
  | "EMPTY_REPOSITORY"   // Code-first folder contains no source files (or only .git metadata)
  | "UNREADABLE_DOC"     // Scanned/corrupt PDF or missing Drive permissions
  | "AUTH_REQUIRED"
  | "SIZE_LIMIT_EXCEEDED";

interface RepoSourceInput {
  inputCategory: "code_repo" | "spec_document" | "prompt_only";
  sourceType: "local_folder" | "github" | "zip_upload" | "gdrive" | "pdf_doc" | "idea_prompt";
  uriOrPath: string;
  branchOrRef?: string;
  authContext?: { installationId?: string; tokenRef?: string };
}

interface RawIngestionResult {
  valid: boolean;
  errorCode?: IngestionErrorCode;
  userMessage?: string;      // e.g., "No valid folder or source files found to start with."
  ingestionId: string;
  s3RawUri: string;          // Immutable archive (.git removed) or extracted spec bundle
  strippedGitDetected: boolean;
  secretScanPassed: boolean;
  redactedFiles: string[];
  fileTreeSummary: FileNode[];
  extractedDocSummary?: string; // Structured summary when starting from PDF / Google Drive
  sizeBytes: number;
}

interface RepoSourceProvider {
  ingest(input: RepoSourceInput): Promise<RawIngestionResult>;
}
```

### Interface 2: `UserAgent` ↔ `RepoAgent` Orchestration & Tools
```typescript
type ProblemMode = "existing_tests" | "new_feature" | "bug_injection" | "from_starter";

interface AssessmentSpec {
  assessmentId: string;
  specVersion: number;
  s3RawUri: string;
  problemMode: ProblemMode;
  problemGoal: string;
  selectedExistingTests: string[];   // Tests user picked from discovery
  customTestPrompts: string[];       // New tests requested by user
  evaluationCriteria: Criterion[];   // Main grading rubric
  timeLimitMinutes: number;
  networkPolicy: NetworkPolicy;
  computeProfile: "cpu_standard" | "cpu_high" | "gpu_t4" | "gpu_a10g";
}

interface RepoAgentTools {
  resetWorkspaceToRaw(s3RawUri: string): Promise<void>;
  discoverExistingTests(): Promise<DiscoveredTestSuite[]>;
  runPreflightAndBudgetCheck(slaSeconds: number): Promise<PreflightReport>;
  writeStarterAndTests(patchPlan: PatchPlan): Promise<void>;
  verifyTestSuite(runAgainst: "starter" | "reference"): Promise<TestRunResult>;
  publishBuildRevision(revision: number): Promise<AssessmentBuildRef>;
}

interface ConversionTaskControl {
  startOrUpdateTask(spec: AssessmentSpec): Promise<{ taskId: string; revision: number }>;
  cancelActiveTask(taskId: string, reason: "superseded_by_user" | "aborted"): Promise<void>;
  subscribeProgress(taskId: string): AsyncIterable<TaskProgressEvent>;
}
```

### Interface 3: `PreflightValidator` (Feasibility, Test Discovery & Runtime Spec)
Validates that the input has runnable code and test cases (explicitly surfacing `NO_TESTS_FOUND` if none exist), produces the agent-readable `RuntimeExecutionSpec` (for Python, Java, Go, TypeScript, etc.), and protects against broken builds or slow ML training loops.
```typescript
type PreflightBlockReason =
  | "EMPTY_WORKSPACE"
  | "NO_TESTS_FOUND"         // Agent warns user: no test cases found to evaluate
  | "UNSUPPORTED_RUNTIME"
  | "MISSING_EXTERNAL_DEPS"
  | "RUNTIME_BUDGET_EXCEEDED";

interface RuntimeExecutionSpec {
  language: "python" | "java" | "golang" | "typescript" | "javascript" | "cpp" | "other";
  runtimeVersion: string;            // e.g., "python3.11", "go1.22", "jdk21"
  setupCommand?: string;             // e.g., "pip install -r requirements.txt" | "go mod download"
  runCommand?: string;               // e.g., "python main.py" | "go run ./..." | "mvn exec:java"
  testCommand: string;               // e.g., "pytest -q" | "mvn test" | "go test ./..."
  testPaths: string[];               // Non-editable paths checked by the grading runner
  criteriaMapping: Array<{
    criterionName: string;
    testSelectorOrFiles: string[];
    passRule: "all_pass" | "threshold";
  }>;
  timeoutSeconds: number;
}

interface PreflightReport {
  feasible: boolean;
  blockReason?: PreflightBlockReason;
  userGuidance?: string;             // Actionable message surfaced by UserAgent
  detectedStack: string[];           // e.g., ["python3.11", "pytest", "pytorch"]
  runtimeSpec?: RuntimeExecutionSpec; // Written into runtime_config.json for agents to read
  missingExternalDeps: string[];     // e.g., ["POSTGRES_URL", "OPENAI_API_KEY"]
  estimatedInstallSeconds: number;
  measuredTestRuntimeSeconds: number;
  runtimeBudgetSlaSeconds: number;   // e.g., 180s max per full test cycle
  recommendedCompute: "cpu_standard" | "cpu_high" | "gpu_t4" | "gpu_a10g";
  mitigationsSuggested: Array<{
    type: "downsample_dataset" | "cache_pretrained_weights" | "mock_external_api" | "reduce_epochs";
    description: string;
    autoApplicable: boolean;
  }>;
}
```

### Interface 4: `SnapshotProvisioner` (Fixing Slow Workspace Startup)
**Why OpenRound feels slow today:** Cold-booting a VM/container, pulling base layers, installing `pip`/`npm` packages, cloning code, and booting `code-server` on demand takes minutes *after* the candidate clicks "Start".

**Solution Architecture:**
1. **Author-Time Golden Snapshot:** When the hiring manager clicks **Approve & Publish** after their Dry-Run, OpenRound bakes a complete machine/container snapshot containing:
   - Installed dependencies (`node_modules`, `.venv`, system packages)
   - Cached ML weights / downsampled datasets on local NVMe
   - **Pre-indexed codebase map + embeddings** (so the AI agent does zero cold repo-scanning!)
   - Non-editable test files (`chmod 444` / `eval-owner` permissions)
   - `code-server` + OpenCode CLI + Local LLM Proxy pre-started in systemd/supervisor
2. **Onboarding Pre-Warming:** OpenRound's onboarding flow has 4–5 informational steps (as seen in the "Try the environment" flow). The moment the candidate opens Step 1, the provisioner asynchronously boots a warm sandbox from the Golden Snapshot so by Step 4–5, the IDE attaches in **< 5–10 seconds**.

```typescript
interface SnapshotProvisioner {
  bakeGoldenSnapshot(buildRef: AssessmentBuildRef): Promise<{ snapshotId: string; bootTimeEstimateSec: number }>;
  prewarmCandidateSandbox(candidateSessionId: string, snapshotId: string): Promise<void>;
  attachWorkspace(candidateSessionId: string): Promise<{ codeServerUrl: string; wsSyncToken: string }>;
}
```

### Interface 5: `WorkspaceSync` & Server-Side Shadow Git (Zero-Git Persistence)
Candidates see **no `.git` directory** in their workspace (preventing history leaks). Instead, persistence and diff history live server-side:
- A lightweight file-watcher daemon pushes incremental changed files every **30 seconds** (plus immediately before test runs and on submit), ignoring build caches (`node_modules`, `__pycache__`, `.venv`, large checkpoints).
- The backend commits each synced batch into a **Server-Side Shadow Git** repository (`shadow-git/{session_id}.git`), giving:
  1. Instant crash/disconnect recovery onto a fresh sandbox.
  2. Exact commit-by-commit diff timeline for the hiring manager.
  3. Clean candidate diff extraction to replay against the immutable server-side test suite.

### Interface 6: `SandboxLLMProxy` & Agent Speed Optimization (Now vs. Future)
```typescript
interface LLMProxyConfig {
  sessionId: string;
  phase: "authoring" | "candidate";
  allowedModels: string[];
  tokenBudgetMax: number;
  baseUrl: string; // e.g., http://127.0.0.1:4099/v1 (OpenAI/Anthropic compatible)
}

interface AgentTelemetryEvent {
  eventId: string;
  sessionId: string;
  timestampMs: number;
  agentClient: "openround_ui" | "opencode_cli" | "claude_code" | "custom_cli";
  eventType: "prompt" | "model_response" | "tool_call" | "test_run" | "file_save";
  model: string;
  latencyMs: number;
  tokensIn: number;
  tokensOut: number;
  payloadRef: string; // S3/DB pointer to full prompt, tool args, and response
}
```

**How AI Runs Now vs. Future (and How We Fix Agent Slowness):**
- **Now:** Built-in sidebar agent running inside the workspace, often slow because it cold-scans files, sends bloated uncached context per turn, and uses a single heavy frontier model for every grep/read/edit step.
- **Future Architecture:**
  1. **Unified Local LLM Proxy:** Both the built-in IDE chat and terminal CLIs (**OpenCode**, Claude Code, Codex) point to `127.0.0.1:4099/v1`—no API keys exposed in the sandbox, unified telemetry for prompts/time/cost.
  2. **3-Part Latency Optimization:**
     - **Snapshot-Time Repo Indexing:** Pre-compute AST/symbol map & file tree during Golden Snapshot baking so the agent navigates directly to files instead of wasting 3–5 tool-call round trips grepping.
     - **Tiered Model Routing:** Route fast read/search/summarization calls to a low-latency model (`flash` / `haiku`-class), reserving frontier reasoning models for architectural edits and debugging.
     - **Prompt Prefix Caching + Streaming Tool Execution:** Keep system prompt + repo map + `README.md` as a stable cached prefix and stream partial edits/terminal output immediately.

### Interface 7: `NetworkEgressPolicy` (Author-Configurable)
```typescript
interface NetworkPolicy {
  mode: "allowlist" | "open_internet";
  allowedDomains: string[];          // e.g., ["pypi.org", "registry.npmjs.org", "api.stripe.com"]
  allowAgentWebSearch: boolean;      // Controls whether AI agent can search public web
  blockPrivateMetadataCidrs: true;   // Always block 169.254.169.254 (EC2 IMDS) & internal VPCs
}
```

### Interface 8: `EvaluationEngine` & Criteria Scorecard
```typescript
interface EvaluationScorecard {
  sessionId: string;
  overallVerdict: "strong_pass" | "pass" | "borderline" | "fail";
  criteriaBreakdown: Array<{
    criterionName: string;
    weight: number;
    score: number;
    evidence: string[];              // Exact test names, diff lines, or prompt IDs
  }>;
  outcome: {
    immutableTestsPassed: number;
    immutableTestsTotal: number;
    testRunLogsUri: string;
    tamperAttemptDetected: boolean;  // True if candidate modified read-only test paths
  };
  timeTelemetry: {
    totalElapsedSec: number;
    activeCodingSec: number;
    waitingOnAgentSec: number;
    timeToFirstTestRunSec: number;
    testRunCount: number;
  };
  aiCollaboration: {
    totalPrompts: number;
    totalTokens: number;
    promptQualitySummary: string;    // Context framing, steering after errors, verification
    highlightedPrompts: string[];
  };
}
```

---

## 4. Edge Cases & "Issues That Come in the Middle"

| Stage | Issue / Failure Mode | Architectural Mitigation |
| :--- | :--- | :--- |
| **Input / Ingestion** | User passes a non-existent folder, empty directory, or unreadable PDF. | `RepoSourceProvider` fails fast with `INVALID_SOURCE`, `EMPTY_REPOSITORY`, or `UNREADABLE_DOC`; `UserAgent` explains cleanly and prompts for a valid source or switching to Idea-First scaffolding. |
| **Test Discovery** | Repo has zero test files or unclear acceptance checks. | `PreflightValidator` raises `NO_TESTS_FOUND`; `UserAgent` asks whether to generate tests from a goal (`new_feature`) or inject a bug (`bug_injection`) instead of silently publishing an untestable task. |
| **Build / Runtime** | ML training or integration suite takes 30+ minutes; private DB/API keys missing. | Runtime Budget SLA flags slow loops early and suggests downsampling/pre-cached weights or mock sidecars before publishing. |
| **Mid-Build Revision** | Hiring manager says *"Change the test case"* while `RepoAgent` is halfway through or after review. | `ConversionTask` `rev N` is marked `superseded`; `RepoAgent` runs `resetWorkspaceToRaw(s3RawUri)` for structural changes (or patches for minor edits) and produces `rev N+1`. |
| **Candidate Cheating** | Candidate edits visible test files (`assert True`), checks `git log`, or probes `169.254.169.254`. | `.git` is completely absent; tests are read-only in workspace and re-verified against immutable S3 `AssessmentBuild` tests on submit; IMDS/private CIDRs are hard-blocked. |
| **Slow UX / Disconnects** | Candidate waits minutes for IDE boot, AI agent lags, or browser tab drops mid-session. | Author-time Golden Snapshot + onboarding Steps 1–4 pre-warming gives `<10s` boot; pre-indexed repo maps + tiered model routing cut AI latency; 30s sync to Shadow Git recovers disconnects seamlessly. |

---

## 5. Phased Build Roadmap (v0 → v2)

| Phase | Scope | Goal |
| :--- | :--- | :--- |
| **v0 (Local Folder POC)** | Local folder input + simple test file (e.g. `pytest` / `vitest`). Strip `.git`, run `UserAgent` + `RepoAgent` with `reset_workspace_to_raw`, discover tests, mark read-only, verify pass/fail + capture prompt/time log. | Validate the two-agent loop & test-discovery UX end-to-end with zero cloud infra overhead. |
| **v1 (Production Core)** | GitHub `RepoSourceProvider`, S3 raw/build storage, Docker/EC2 Golden Snapshots, onboarding pre-warming, 30s Workspace Sync → Shadow Git, Local LLM Proxy (UI + OpenCode CLI), Author Dry-Run sandbox, Criteria Scorecard. | Full self-serve custom assessments for Frontend, Backend, and AI/Agent repos. |
| **v2 (Scale & Platform Moats)** | GPU EC2 compute profiles + ML dataset downsampling/checkpoint caching, Simulated Traffic/Chaos sidecars (live webhook/load testing inside sandbox), and Automated Post-Submit Code Defense (AI viva on the candidate's Shadow Git diff). | Differentiate far beyond SWE-bench/HackerRank into realistic production & ML engineering. |

---

## 6. Key Interview Defense Talking Points (Tradeoffs)

1. **Why two agents (`UserAgent` + `RepoAgent`) instead of one?**
   Repo ingestion, dependency resolution, and test execution take 10–60s; keeping `UserAgent` lightweight and conversational prevents UI freezing, while `ConversionTask` + `reset_workspace_to_raw` lets the user interrupt and pivot test cases cleanly without corrupting workspace state.
2. **Why strip `.git` completely instead of just squashing commits in the sandbox?**
   Even a single commit or `.git/config` metadata creates risk if an author wants zero git artifacts or tries to inspect reflogs. Moving version history into a **Server-Side Shadow Git** gives hiring managers full diff replay and disconnect recovery while keeping the sandbox dead-simple.
3. **Why show all test cases to candidates *and* re-run immutable tests on the server?**
   Visible, non-editable tests give candidates the fast feedback loop real engineers expect (especially when steering an AI agent like OpenCode), while server-side re-verification against the immutable `AssessmentBuild` tests prevents `chmod`/root bypasses or hardcoded test tampering.
4. **Why Author-Time Golden Snapshots + Onboarding Pre-Warming?**
   It solves two problems at once: authors *must* verify their assessment works before inviting anyone (eliminating broken candidate experiences), and baking that verified state into a snapshot plus warming during Steps 1–4 cuts candidate launch wait from minutes to seconds.
