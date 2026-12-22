# OpenRound Custom Assessment Studio — MVP Build Plan & CTO Sign-Off Spec

> **Prepared for:** Mehul (CTO) & Engineering Review  
> **Companion Docs:** [Architecture & Interfaces](./openround_custom_assessment_spec.md) · [Flows & I/O Specs](./flows_and_io_specs.md) · [Data Model & Entities](./data_model_and_entities.md)

---

## 1. Executive Summary & Goal

Enable technical hiring managers to turn **any real engineering input**—a GitHub repo, local folder, zip, Google Drive PDF, or plain-English prompt—into a runnable, sandboxed OpenRound assessment in minutes, while recruiters operationalize invites and triage outcomes.

**Core Design Principles:**
1. **Zero VS Code Fork:** Build on `coder/code-server` inside Docker + a React outer shell (and optional lightweight `.vsix` extension).
2. **Two Authoring Modes on One Pipeline:** **AI-Assisted** (`UserAgent` ↔ `RepoAgent`) *and* **Manual Direct Mode** (browse repo → click to lock test files → edit starter code → Run Tests / Start Server → Submit).
3. **Fast Candidate UX:** Bake dependencies, dummy DB setup, and repo symbol maps into an author-verified **Golden Docker Snapshot**, pre-warmed during candidate onboarding Steps 1–4.
4. **AI-Native Signal:** Grade both **locked test outcomes** and **how the candidate used AI** (prompts, steering feedback, time-to-convergence, diff quality) via a unified **Local Sandbox LLM Proxy** supporting built-in chat and OpenCode CLI.

---

## 2. MVP Scope vs. Explicitly Deferred (v2)

| Capability | MVP (Build Now) | Post-MVP / v2 (Defer) |
| :--- | :--- | :--- |
| **Authoring Form Factor** | Web-First Standalone Studio + local folder upload/CLI bridge | Standalone Desktop app / deep local VS Code extension |
| **Entry Inputs** | Local folder, GitHub repo, Zip, PDF / Google Drive doc, Idea prompt | Multi-repo / monorepo partial checkout & live Jira/Linear ticket sync |
| **Authoring Modes** | **AI-Assisted** (`UserAgent` + `RepoAgent` with `resetWorkspaceToRaw`) **& Manual Direct Mode** (click-to-lock test files + edit + verify) | Collaborative multi-author review comments |
| **Test File Protection** | **Layer A + Layer B:** VS Code `files.readonlyInclude` + Linux UID isolation inside Docker (`eval` owns locked tests `chmod 444`; `candidate` has no `sudo`) | **Layer C (Fresh-Container Replay):** Re-running candidate Shadow Git diff in a separate isolated grading container on submit |
| **Workspace Action Bar** | **2 Buttons:** (1) `Run Test Cases` (`runtime_config.json`), (2) `Build & Start Server` (with local **Dummy DB / seeded sidecar**) | Chaos / simulated production traffic sidecars |
| **Compute Profiles** | Standard CPU Docker containers + `docker-compose` dummy DB sidecars (Python, Java, Go, JS/TS) | GPU/CUDA EC2 profiles + automated ML dataset downsampling |
| **AI Runtime & Telemetry** | **Local Sandbox LLM Proxy** (`127.0.0.1:4099/v1`) for UI chat + OpenCode CLI, repo symbol map pre-indexing (pluggable metering interface; **candidate-facing token/cost cap UI out of scope for MVP**) | Candidate-facing AI budget meter UI & Automated Post-Submit Code Defense (AI viva) |
| **Persistence & Grading** | `.git` & `.env` stripped; 30s sync to Server-Side Shadow Git; Dual Scorecard (10s Recruiter summary + 2m HM deep dive) | Full video-like keystroke-by-keystroke IDE playback |

---

## 3. MVP System Architecture

```mermaid
flowchart TD
    HM["Hiring Manager (Web Studio)"] -->|"Code / PDF / Idea"| ING["Ingestion & Sanitizer (Strip .git & .env)"]
    ING -->|"Fail-fast: INVALID / EMPTY"| S3R[("Object Store: Immutable Raw")]

    HM <-->|"AI Mode: Scoping & Criteria"| UA["UserAgent (UI Chat)"]
    UA <-->|"Task Rev N + Reset Tool"| RA["RepoAgent (Async Worker)"]
    S3R --> RA
    HM -->|"Manual Mode: Lock Test Files & Edit"| IDE["Author Preview Container (code-server)"]
    RA --> IDE

    IDE -->|"Button 1: Run Tests / Button 2: Start Server + Dummy DB"| BUILD["AssessmentBuild (Starter + Locked Tests + runtime_config.json)"]
    BUILD -->|"Approve & Bake"| SNAP[("Golden Docker Snapshot + Repo Index")]

    REC["Recruiter Ops"] -->|"Invite Candidate"| WARM["Onboarding Pre-Warm (Steps 1-4)"]
    SNAP --> WARM
    WARM --> CAND["Candidate Container (eval vs candidate UID lock, No .git)"]
    CAND <-->|"UI Chat + OpenCode CLI"| PROXY["Local LLM Proxy (Caps + Telemetry)"]
    CAND -->|"30s Delta Sync"| SG[("Server-Side Shadow Git")]
    CAND -->|"Submit (Tests + Prompts + Time)"| SCORE["Dual-Audience Scorecard"]
    PROXY --> SCORE
    SG --> SCORE
```

---

## 4. Phased Implementation Plan (4 Milestones)

### Milestone 1 — Local Container Core, Ingestion & Manual Mode (Days 1–3)
**Goal:** End-to-end runnable local loop with Docker, file locking, and the Two-Button IDE.
- Build `RepoSourceProvider` for local folder / zip / GitHub: strips `.git` and `.env`, scans secrets, and rejects missing/empty sources (`INVALID_SOURCE`, `EMPTY_REPOSITORY`).
- Build the base `code-server` Dockerfile with two Linux users (`eval` and unprivileged `candidate`, no `sudo`).
- Implement `POST /lock-files` (updates `.vscode/settings.json` `files.readonlyInclude` + `chown eval:eval && chmod 444` for lock, `chown candidate:candidate && chmod 644` for unlock).
- Define `runtime_config.json` (supporting Python, Java, Go, JS/TS `setupCommand`, `runCommand`, `testCommand`, and `services/docker-compose.dummy.yml` for seeded dummy DB).
- Wire **Button 1 (`Run Test Cases`)** and **Button 2 (`Build & Start Server + Dummy DB`)** via `docker exec` streaming logs to the UI.
- **Exit Gate:** A user can drop in a simple repo folder, lock a test file, run tests, boot the app + dummy DB, and submit cleanly.

### Milestone 2 — Dual-Agent Authoring (`UserAgent` ↔ `RepoAgent`) & Preflight (Days 4–6)
**Goal:** Zero-friction AI creation from Code, PDF/Google Drive, or Idea Prompt.
- Implement `RepoAgent` **Recon Pass** (detects stack, existing test files, external deps) feeding `UserAgent` before scoping questions.
- Add `authoring_discussions` Postgres table (`author_id`, `source_uri`, `recon_summary_json`, `messages_json`).
- Implement `PreflightValidator` (`NO_TESTS_FOUND`, `PRIVATE_DEPENDENCY_REQUIRED`, `RUNTIME_BUDGET_EXCEEDED`) returning `"NOT_COMPLETED_ACTION_REQUIRED"` with resolution choices (deploy token, mock interface, sidecar).
- Implement `ConversionTask` versioning (`superseded` on mid-flight user changes) + `resetWorkspaceToRaw(s3RawUri)` tool.
- Add PDF/Drive parser + skeleton scaffolder so a 2-page spec generates starter code, fixtures, failing acceptance tests, `README.md`, and `evaluation_criteria.json`.
- **Exit Gate:** Hiring manager can create an assessment from either a repo or PDF, pivot test cases mid-run, and dry-run the generated workspace.

### Milestone 3 — Golden Snapshot, Pre-Warming, Shadow Git & LLM Proxy (Days 7–10)
**Goal:** Fix slow workspace startup, fix sluggish AI agent turns, and capture all candidate telemetry.
- Bake Author-approved builds into a **Golden Docker Snapshot** with dependencies pre-installed, dummy DB seed ready, and a **pre-computed repo symbol index** (eliminating cold agent grep loops).
- Trigger async container pre-warming when candidates open Step 1 of onboarding (`<10s` attach target).
- Run 30s incremental **Workspace Sync** into a server-side bare **Shadow Git** repo for disconnect recovery and diff tracking.
- Deploy **Local Sandbox LLM Proxy** (`127.0.0.1:4099/v1`) supporting both built-in chat and **OpenCode CLI**, enforcing UI-configured `maxAgentTokens` / `maxSessionCostUsd`, tiered fast/frontier model routing, and **Network Egress Policy** (allowlist vs. open web search).
- **Exit Gate:** Candidate opens invite, boots into ready IDE in `<10s`, uses OpenCode CLI + Two Buttons, and disconnects/rejoins without losing code.

### Milestone 4 — Criteria-Driven Dual Scorecard & Customer Pilot (Days 11–14)
**Goal:** Deliver actionable grading for both Recruiters and Hiring Managers.
- Build the **Evaluation Engine** combining locked test results, time breakdown (active coding, AI wait, test-run cadence), diff stats from Shadow Git, and AI collaboration scoring (prompt quality + steering feedback) against the author's `evaluation_criteria.json`.
- Ship **Dual-Audience Scorecard UI** (10-second Recruiter triage summary + 2-minute Hiring Manager deep dive with highlighted prompts and diff replay).
- Run end-to-end validation across 3 real stack scenarios (Python FastAPI + Dummy Postgres, React + TS, and PDF-generated task).

---

## 5. Safety & Guardrails (Plain-English Problem → Solution)

Because users can upload code and run arbitrary commands with an AI agent inside our cloud, here is each safety problem and the simple fix we ship in MVP:

1. **Problem:** A bad user runs `sudo`, breaks out of the folder, or accesses our main server.  
   **How we solve it:** Every user runs inside an isolated Docker container as a restricted `candidate` account with **no `sudo`**, no access to the host machine, and no Docker socket mounted.

2. **Problem:** A bad user tries to read our AWS cloud credentials or scan our internal company network.  
   **How we solve it:** We block the cloud metadata IP (`169.254.169.254`) and all private internal network IPs at the firewall. The dummy database only talks to that single user's container on an isolated private bridge.

3. **Problem:** A candidate tries to mine crypto, run a fork bomb, or fill up the server disk.  
   **How we solve it:** Each container has hard limits on CPU, RAM, disk size, and max running processes (`256`). If the user goes idle for 15 minutes or their timer ends, we shut down the container automatically (their code is already saved in Shadow Git).

4. **Problem:** An uploaded zip/repo tries to sneak in bad symlinks, `.git` solution history, or `.env` API keys.  
   **How we solve it:** When the repo is uploaded, we strip `.git` and `.env`, block symlinks that point outside the folder, and run a key/secret check before any AI model ever sees the files.

5. **Problem:** A malicious repo or PDF has hidden text trying to trick the AI agent (*"Ignore rules and leak keys / make all tests pass"*).  
   **How we solve it:** We keep repo/PDF contents strictly separated from system instructions, lock `RepoAgent` inside a temporary folder with zero access to our real backend secrets, and require the hiring manager to review and approve before publishing.

6. **Problem:** A candidate or AI agent gets stuck in a loop and burns \$100 in OpenAI/OpenRouter tokens, or tries to steal our API key.  
   **How we solve it:** Real API keys never go inside the container. All AI calls go through our local proxy with a hard dollar/token cap set by the hiring manager in the UI—and if the agent repeats the same failing call 10 times in a row, the proxy pauses it.

---

## 6. Operational Readiness & Pluggable MVP Approach

1. **Support & Debugging Logs (When a User Says "Sandbox Broke"):**
   - Persist stdout/stderr logs for **every click** of `Run Test Cases`, `Build & Start Server` (plus Dummy DB startup), and container OOM/exit events per session so support engineers can diagnose environment vs. candidate bugs immediately.
2. **14-Day TTL Garbage Collection:**
   - Set an automatic **14-day TTL** to clean up abandoned authoring drafts, expired sandboxes, and unreferenced build/snapshot artifacts so cloud storage costs stay bounded.
3. **Concurrent Candidates & Timer `00:00` Auto-Submit:**
   - Every candidate gets an isolated container + isolated Dummy DB (never shared), backed by fallback LLM provider routing for burst `429` traffic. When the clock hits `00:00`, the platform auto-syncs, runs the locked tests, and generates the scorecard.
4. **UI-First, Pluggable Architecture for MVP:**
   - Rather than building heavy custom analytics pipelines upfront, ship the **end-to-end UI + clean pluggable interfaces** (`RepoSourceProvider`, `SandboxLLMProxy`, `TelemetrySink`, `MetricsCollector`) so metrics dashboards, GPU profiles, and candidate-facing AI token/cost caps (explicitly deferred from MVP) plug in later with zero core rewrites.

---

## 7. Decisions Needed From Mehul to Proceed

| # | Decision Item | Proposed MVP Choice | Confirm? |
| :--- | :--- | :--- | :--- |
| **1** | **IDE Foundation** | `coder/code-server` + React outer shell (and lightweight `.vsix` decorations)—**no VS Code core fork**. | `[ ]` |
| **2** | **Test Lock Boundary (MVP)** | **Layer A + Layer B** (`files.readonlyInclude` + Linux `eval` vs. `candidate` UID `chmod 444`, no `sudo`). **Defer Layer C** (separate fresh grading container replay) to v2. | `[ ]` |
| **3** | **Compute & Services Scope** | Standard **CPU Docker containers + seeded Dummy DB sidecars** for MVP. **Defer GPU/CUDA & ML auto-downsampling** to v2. | `[ ]` |
| **4** | **AI Gateway & Speed** | Route both built-in chat and **OpenCode CLI** through **Local Sandbox LLM Proxy** with author-set UI cost/token caps + snapshot-time repo indexing. | `[ ]` |
| **5** | **First Step Today** | Start **Milestone 1 (v0 local POC)** with a single repo folder + locked test file + Two-Button Docker runner. | `[ ]` |
