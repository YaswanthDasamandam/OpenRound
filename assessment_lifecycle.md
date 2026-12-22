# Assessment Lifecycle — Tables & Statuses

## 1. Tables

| Table | Core Columns |
| :--- | :--- |
| **`assessments`** | `assessment_id (PK)`, `org_id`, `created_by`, `title`, `current_revision`, `status`, `locked_upload_id`, `created_at`, `updated_at` |
| **`assessment_uploads`** | `upload_id (PK)`, `assessment_id (FK)`, `revision`, `source_type` (`mcp \| web_zip`), `s3_archive_uri`, `sha256`, `size_bytes`, `files_count`, `status`, `error_code`, `created_at` |
| **`assessment_verifications`** | `verification_id (PK)`, `assessment_id (FK)`, `upload_id (FK)`, `revision`, `status`, `current_gate`, `failed_gate`, `error_code`, `checks_json`, `errors_json`, `logs_tail`, `preview_url`, `started_at`, `finished_at`, `worker_id`, `lease_expires_at` |

---

## 2. Statuses

### `assessment_uploads.status`
| Status | Meaning |
| :--- | :--- |
| `packaging` | Local folder is being filtered and compressed into `.tar.gz` / `.zip`. |
| `uploading` | Presigned upload to S3 is in progress. |
| `uploaded` | Archive arrived intact (SHA-256 & size verified); ready to verify. |
| `upload_failed` | Network drop, timeout, checksum mismatch, or size cap exceeded; prior revisions untouched. |

### `assessment_verifications.status`
| Status | Meaning |
| :--- | :--- |
| `queued` | Verification job enqueued after `verify_assessment` call. |
| `verifying` | Running Gates 1–4 (`HYGIENE_GATE` → `MANIFEST_GATE` → `SETUP_OR_DOCKER_GATE` → `TEST_GATE`). |
| `verified` | All 4 gates passed; preview URL ready for review. |
| `failed` | Failed a gate (`SIZE_LIMIT_EXCEEDED`, `INVALID_MANIFEST`, `SETUP_FAILED`, `TEST_TIMEOUT`, etc.). |
| `superseded` | Cancelled/replaced by a newer upload revision or newer verification request. |

### `assessments.status`
| Status | Meaning |
| :--- | :--- |
| `draft` | `assessment_id` created; at least one upload exists or is in progress. |
| `verifying` | Latest uploaded revision is currently running backend verification. |
| `verified` | Latest revision passed all verification gates; awaiting dashboard review. |
| `failed` | Latest revision failed verification; awaiting updated push. |
| `locked_published` | Final lock clicked in Web Dashboard; immutable and open for candidate invites. |
| `archived` | Retired from active invites (14-day TTL cleanup for unreferenced drafts). |
