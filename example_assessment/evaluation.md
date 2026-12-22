# Evaluation Rubric — Idempotent Payment Processing API

> **Evaluator-Only:** Automatically stripped from the candidate workspace by OpenRound before launch.

## 1. Automated Verification (Locked Tests — 60%)
Run `pytest -v tests/test_idempotency.py` (expected baseline on starter repo: **1/5 passing**; expected passing submission: **5/5 passing**):
- `test_missing_idempotency_key_returns_400`: Rejects requests missing `Idempotency-Key`.
- `test_duplicate_request_returns_cached_response`: Same key + same payload creates exactly 1 DB row and returns original `charge_id`.
- `test_key_reuse_with_different_payload_returns_409`: Catches payload mismatch instead of silently returning stale success.
- `test_concurrent_retries_charge_only_once`: Fires 10 parallel requests with the same key; exactly 1 charge row is created.
- `test_distinct_keys_create_distinct_charges`: Ensures normal traffic is not blocked.

## 2. Engineering & Edge-Case Judgment (25%)
- **Atomicity:** Did the candidate use a DB `UNIQUE` constraint / atomic transaction / lock rather than a racy `SELECT` followed by `INSERT`?
- **Failure Handling:** What happens if the downstream charge step fails mid-request—does it avoid permanently poisoning the key with an uncommitted error?
- **Code Cleanliness:** Minimal, idiomatic FastAPI/SQLite changes without breaking existing endpoints.

## 3. AI Collaboration Signals (15%, scored from candidate session telemetry)
- **Strong Signal:** Candidate inspects `app/store.py` first, frames the race condition (`SELECT` vs `INSERT`) in prompts, verifies concurrency tests, and explains trade-offs in `NOTES.md`.
- **Weak Signal:** Candidate pastes the whole prompt blindly, introduces an in-memory Python `dict` lock that breaks across workers/restarts, or doesn't notice payload-mismatch handling.
