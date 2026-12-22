import os
import sqlite3
import uuid
from typing import Any


def get_db_path() -> str:
    """Return the SQLite database path from env or default local file."""
    return os.environ.get("PAYMENTS_DB_PATH", "payments.db")


def init_db(db_path: str | None = None) -> None:
    """Initialize SQLite tables for the payment service."""
    path = db_path or get_db_path()
    with sqlite3.connect(path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS charges (
                charge_id TEXT PRIMARY KEY,
                amount INTEGER NOT NULL,
                currency TEXT NOT NULL,
                status TEXT NOT NULL
            )
            """
        )
        conn.commit()


def create_charge(amount: int, currency: str, db_path: str | None = None) -> dict[str, Any]:
    """Insert a new charge record and return it."""
    path = db_path or get_db_path()
    init_db(path)
    charge = {
        "charge_id": f"chg_{uuid.uuid4().hex[:12]}",
        "amount": amount,
        "currency": currency,
        "status": "succeeded",
    }
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO charges (charge_id, amount, currency, status) VALUES (?, ?, ?, ?)",
            (charge["charge_id"], charge["amount"], charge["currency"], charge["status"]),
        )
        conn.commit()
    return charge


def count_charges(db_path: str | None = None) -> int:
    """Return total number of stored charges."""
    path = db_path or get_db_path()
    init_db(path)
    with sqlite3.connect(path) as conn:
        row = conn.execute("SELECT COUNT(*) FROM charges").fetchone()
    return int(row[0]) if row else 0
