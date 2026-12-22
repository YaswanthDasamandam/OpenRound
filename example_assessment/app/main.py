from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from app.store import create_charge, init_db


class ChargeRequest(BaseModel):
    amount: int = Field(..., gt=0, description="Charge amount in minor units (e.g. cents)")
    currency: str = Field(..., min_length=3, max_length=3)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title="Idempotent Payment Processing API", lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    """Simple healthcheck endpoint."""
    return {"status": "ok"}


@app.post("/v1/charges", status_code=201)
def post_charge(payload: ChargeRequest) -> dict:
    """Create a payment charge (starter implementation lacks idempotency handling)."""
    if not payload.currency.isalpha():
        raise HTTPException(status_code=400, detail="Invalid currency code")
    return create_charge(amount=payload.amount, currency=payload.currency.upper())
