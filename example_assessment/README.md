# Idempotent Payment Processing API

## Background
You are working on a FastAPI payment service (`app/main.py`) backed by SQLite (`payments.db`). Currently, when a client retries `POST /v1/charges` after a network timeout with the same `Idempotency-Key` header, the endpoint processes the charge a second time—double-charging the customer.

## Your Task
Update `app/main.py` and `app/store.py` so `POST /v1/charges` is safely idempotent:
1. Require an `Idempotency-Key` header (return `400` if missing).
2. If the same `Idempotency-Key` is sent again with the **same request payload**, return the **original response and status code** without creating a second charge.
3. If the same `Idempotency-Key` is reused with a **different amount or currency**, return `409 Conflict`.
4. Handle concurrent duplicate requests safely so two simultaneous requests with the same key never charge twice.

## Workspace Layout
- `app/main.py` — FastAPI routes
- `app/store.py` — SQLite persistence layer
- `requirements.txt` — Python dependencies
- `tests/test_idempotency.py` — Locked acceptance tests (read-only)

## Running Locally
- **Start the server:** `uvicorn app.main:app --host 0.0.0.0 --port 8000`
- **Run tests:** `pytest -v tests/test_idempotency.py`

## Deliverables
- Working implementation in `app/` passing all tests in `tests/test_idempotency.py`.
- Brief note in `NOTES.md` explaining your concurrency/locking choice and any edge cases you considered.
