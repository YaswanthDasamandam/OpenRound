# OpenRound Custom Assessments — Database Tables, Entities & Storage Split

> Companion data model to [flows_and_io_specs.md](./flows_and_io_specs.md) and [openround_custom_assessment_spec.md](./openround_custom_assessment_spec.md).

---

## 1. Entity-Relationship Overview

```mermaid
erDiagram
    USERS ||--o{ ASSESSMENTS : "creates or manages"
    ASSESSMENTS ||--o{ REPO_INGESTIONS : "ingests raw source"
    ASSESSMENTS ||--o{ AUTHORING_DISCUSSIONS : "logs UserAgent chat"
    ASSESSMENTS ||--o{ ASSESSMENT_SPECS : "versions spec"
    ASSESSMENT_SPECS ||--o{ CONVERSION_TASKS : "triggers RepoAgent"
    CONVERSION_TASKS ||--o| ASSESSMENT_BUILDS : "produces build rev N"
    ASSESSMENT_BUILDS ||--o| GOLDEN_SNAPSHOTS : "bakes image"
    ASSESSMENTS ||--o{ CANDIDATE_INVITES : "sends invite"
    CANDIDATE_INVITES ||--o| CANDIDATE_SESSIONS : "starts sandbox"
    GOLDEN_SNAPSHOTS ||--o{ CANDIDATE_SESSIONS : "boots from"
    CANDIDATE_SESSIONS ||--o{ LLM_TELEMETRY_EVENTS : "streams AI usage"
    CANDIDATE_SESSIONS ||--o| EVALUATION_SCORECARDS : "graded into"
```

---

## 2. Storage Architecture Split (What Lives Where?)

| Storage Tier | Stored Data | Why? |
| :--- | :--- | :--- |
| **PostgreSQL (Relational Core)** | Users, Assessments, Specs, `ConversionTasks`, `AuthoringDiscussions`, Invites, Session state, Scorecards | Transactional integrity, task state machines, audit trails, fast dashboard queries. |
| **S3 / Object Storage** | Sanitized raw bundles, `starter_workspace/`, immutable `tests/`, `runtime_config.json`, `repo_symbol_index.json`, Shadow Git repos, raw LLM prompt/response payloads, test logs | Large blobs & immutable artifacts; cheap versioning (`rev_1`, `rev_2`) and direct `RepoAgent` reset hydration. |
| **ECR / AMI / NVMe Cache** | Golden Docker images and pre-baked EC2/VM snapshots | Sub-10s sandbox pre-warming without re-installing dependencies. |
| **Redis + Event Stream** | Task cancellation flags (`superseded`), live `UserAgent` progress streams, sandbox heartbeat/idle timers | Real-time pub/sub and sub-millisecond budget enforcement in `SandboxLLMProxy`. |

---

## 3. Tables Mapped by Flow

### Core Identity & Assessment Root
| Table | Key Columns | Purpose |
| :--- | :--- | :--- |
| **`users`** | `user_id (PK)`, `org_id`, `email`, `name`, `active_mode` (`hiring_manager \| recruiter`), `created_at` | Supports one person toggling between **Hiring Manager** (author/reviewer) and **Recruiter** (ops/invites) states. |
| **`assessments`** | `assessment_id (PK)`, `org_id`, `created_by (FK users)`, `title`, `status` (`draft \| dry_run \| published \| archived`), `published_build_id`, `published_snapshot_id`, `estimated_cost_usd`, `max_cost_usd`, `created_at` | Top-level catalog entry shown in "My Assessments" and Recruiter invite dropdowns. |

---

### Flow 1 — Ingestion & Sanitization
| Table | Key Columns | Purpose |
| :--- | :--- | :--- |
| **`repo_ingestions`** | `ingestion_id (PK)`, `assessment_id (FK)`, `author_id (FK)`, `input_category` (`code_repo \| spec_document \| prompt_only`), `source_type` (`github \| local_folder \| zip_upload \| gdrive \| pdf_doc \| idea_prompt`), `source_uri`, `s3_raw_uri`, `valid (bool)`, `error_code` (`INVALID_SOURCE \| EMPTY_REPOSITORY \| UNREADABLE_DOC`), `git_stripped (bool)`, `redacted_files_json`, `file_count`, `size_bytes`, `created_at` | Stores the immutable, `.git`-stripped & secret-scrubbed S3 raw pointer so `RepoAgent` can reset cleanly anytime. |

---

### Flow 2 — Recon & Two-Agent Scoping (`RepoAgent` ↔ `UserAgent`)
| Table | Key Columns | Purpose |
| :--- | :--- | :--- |
| **`authoring_discussions`** | `discussion_id (PK)`, `assessment_id (FK)`, `author_id (FK)`, `author_username`, `source_uri`, `recon_summary_json`, `messages_json`, `created_at`, `updated_at` | Audit & resume log capturing **who** created the assessment, **the repo/doc path**, `RepoAgent`'s initial recon summary, and the full **`UserAgent` conversation**. |
| **`assessment_specs`** | `spec_id (PK)`, `assessment_id (FK)`, `spec_version (int)`, `authoring_mode` (`ai_assisted \| manual \| hybrid`), `ingestion_id (FK)`, `problem_mode`, `problem_goal`, `selected_tests_json`, `locked_test_paths_json`, `evaluation_criteria_json`, `compute_profile`, `gpu_enabled (bool)`, `max_cost_usd`, `max_agent_tokens`, `network_policy_json`, `time_limit_min`, `created_at` | Versioned source of truth for what the Hiring Manager asked for—covering both AI scoping and Manual locked-test selections, criteria weights, and UI cost caps. |

---

### Flow 3 & Flow 4 — Preflight, `ConversionTask` Revisions & `AssessmentBuild`
| Table | Key Columns | Purpose |
| :--- | :--- | :--- |
| **`conversion_tasks`** | `task_id (PK)`, `assessment_id (FK)`, `spec_id (FK)`, `revision (int)`, `supersedes_task_id (FK nullable)`, `status` (`queued \| running \| blocked \| superseded \| ready_for_review \| failed`), `reset_from_raw (bool)`, `cancel_requested (bool)`, `preflight_report_json`, `blockers_json`, `started_at`, `finished_at` | Tracks `RepoAgent` execution, mid-flight cancellation when the user says *"change the test case"*, and preflight blockers (`PRIVATE_DEPENDENCY_REQUIRED`, `NO_TESTS_FOUND`, `RUNTIME_BUDGET_EXCEEDED`). |
| **`assessment_builds`** | `build_id (PK)`, `assessment_id (FK)`, `task_id (FK nullable)`, `authoring_mode` (`ai_assisted \| manual \| hybrid`), `revision (int)`, `locked_test_paths_json`, `s3_starter_uri`, `s3_tests_uri`, `s3_readme_uri`, `s3_runtime_config_uri`, `s3_eval_criteria_uri`, `baseline_pass_json` (`starter` vs `reference`), `author_verified_passed (bool)`, `dry_run_passed (bool)`, `created_at` | Immutable build package (`rev_N`)—produced by either `RepoAgent` or Manual Direct Submit—reviewed by the Hiring Manager and used by the Grading Runner to re-run untampered tests. |

---

### Flow 5 — Author Dry-Run & Golden Snapshot
| Table | Key Columns | Purpose |
| :--- | :--- | :--- |
| **`golden_snapshots`** | `snapshot_id (PK)`, `assessment_id (FK)`, `build_id (FK)`, `cloud_image_id` (AMI/ECR digest), `compute_profile`, `s3_repo_index_uri`, `dockerfile_hash`, `boot_time_estimate_sec`, `status` (`baking \| ready \| failed`), `created_at` | Points to the pre-baked VM/Docker environment + pre-indexed repo symbol map used for `<10s` candidate boot and fast AI turns. |

---

### Flow 6 — Candidate Invites, Pre-Warm Sandbox & Telemetry
| Table | Key Columns | Purpose |
| :--- | :--- | :--- |
| **`candidate_invites`** | `invite_id (PK)`, `assessment_id (FK)`, `invited_by (FK users)`, `candidate_name`, `candidate_email`, `tags_json`, `invite_token_hash`, `status` (`pending \| opened \| in_progress \| submitted \| expired`), `sent_at` | Powers Recruiter Ops ("Add manually / Send invite / Resend"). |
| **`candidate_sessions`** | `session_id (PK)`, `invite_id (FK)`, `assessment_id (FK)`, `snapshot_id (FK)`, `sandbox_instance_id`, `sandbox_state` (`prewarming \| ready \| active \| submitted \| terminated`), `s3_shadow_git_uri`, `latest_commit_sha`, `tamper_detected (bool)`, `tokens_used`, `cost_incurred_usd`, `started_at`, `last_autosave_at`, `submitted_at` | Tracks live sandbox lifecycle, 30s Shadow Git persistence, disconnect recovery, and hard spend enforcement. |
| **`llm_telemetry_events`** | `event_id (PK)`, `session_id (FK)`, `agent_client` (`openround_ui \| opencode_cli \| claude_code`), `event_type` (`prompt \| response \| tool_call \| test_run`), `model`, `latency_ms`, `tokens_in`, `tokens_out`, `s3_payload_ref`, `created_at` | Append-only event stream emitted by `SandboxLLMProxy` (stored in time-series DB / S3 JSONL with summary counts in Postgres). |

---

### Flow 7 — Immutable Grading & Dual-Audience Scorecard
| Table | Key Columns | Purpose |
| :--- | :--- | :--- |
| **`evaluation_scorecards`** | `scorecard_id (PK)`, `session_id (FK unique)`, `build_id (FK)`, `verdict` (`strong_pass \| pass \| borderline \| fail`), `overall_score`, `immutable_tests_passed`, `immutable_tests_total`, `test_logs_s3_uri`, `recruiter_summary_json`, `hm_deep_dive_json`, `time_telemetry_json`, `ai_collab_json`, `graded_at` | Stores the final server-verified verdict, 10s Recruiter summary, and 2m Hiring Manager evidence breakdown. |
