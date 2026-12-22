from concurrent.futures import ThreadPoolExecutor
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.store import count_charges, init_db


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = str(tmp_path / "test_payments.db")
    monkeypatch.setenv("PAYMENTS_DB_PATH", db_file)
    init_db(db_file)
    with TestClient(app) as test_client:
        yield test_client


def test_missing_idempotency_key_returns_400(client):
    resp = client.post("/v1/charges", json={"amount": 2500, "currency": "USD"})
    assert resp.status_code == 400


def test_duplicate_request_returns_cached_response(client):
    headers = {"Idempotency-Key": "idem-key-001"}
    payload = {"amount": 2500, "currency": "USD"}

    first = client.post("/v1/charges", json=payload, headers=headers)
    second = client.post("/v1/charges", json=payload, headers=headers)

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["charge_id"] == second.json()["charge_id"]
    assert count_charges() == 1


def test_key_reuse_with_different_payload_returns_409(client):
    headers = {"Idempotency-Key": "idem-key-002"}

    first = client.post("/v1/charges", json={"amount": 2500, "currency": "USD"}, headers=headers)
    second = client.post("/v1/charges", json={"amount": 5000, "currency": "USD"}, headers=headers)

    assert first.status_code == 201
    assert second.status_code == 409
    assert count_charges() == 1


def test_concurrent_retries_charge_only_once(client):
    headers = {"Idempotency-Key": "idem-key-concurrent"}
    payload = {"amount": 1999, "currency": "USD"}

    def send_once():
        return client.post("/v1/charges", json=payload, headers=headers)

    with ThreadPoolExecutor(max_workers=10) as pool:
        responses = list(pool.map(lambda _: send_once(), range(10)))

    assert all(r.status_code == 201 for r in responses)
    charge_ids = {r.json()["charge_id"] for r in responses}
    assert len(charge_ids) == 1
    assert count_charges() == 1


def test_distinct_keys_create_distinct_charges(client):
    first = client.post(
        "/v1/charges",
        json={"amount": 1000, "currency": "USD"},
        headers={"Idempotency-Key": "idem-key-a"},
    )
    second = client.post(
        "/v1/charges",
        json={"amount": 1000, "currency": "USD"},
        headers={"Idempotency-Key": "idem-key-b"},
    )

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["charge_id"] != second.json()["charge_id"]
    assert count_charges() == 2
