"""
Promo admin API (curl-friendly). Auth: X-API-Key must equal PROMO_API_KEY, falling back to
ORDERS_API_KEY; if neither is set auth is disabled (same behaviour as the orders board).

  GET  /api/promo/optins                 Counts, plus the most recently changed records
  POST /api/promo/optins                 Record consent for phones you already have consent for
  POST /api/promo/optins/sync-shopify    Import Shopify SMS consent (dry_run=true by default)
"""
from __future__ import annotations

import os
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field

from ..common.redis_client import get_redis
from . import optin, shopify_sync

router = APIRouter(prefix="/api/promo", tags=["promo-admin"])


def _require_key(x_api_key: str | None) -> None:
    key = os.getenv("PROMO_API_KEY") or os.getenv("ORDERS_API_KEY", "")
    if key and x_api_key != key:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")


class ConsentBatch(BaseModel):
    phones: list[str] = Field(min_length=1, max_length=1000)
    status: Literal["opted_in", "opted_out"] = "opted_in"
    source: str = Field(min_length=1, max_length=64, description='e.g. "in_store", "import"')


@router.get("/optins")
async def list_optins(limit: int = Query(20, ge=1, le=200),
                      x_api_key: str | None = Header(default=None)) -> dict:
    _require_key(x_api_key)
    redis = get_redis()
    recent = await redis.zrange(optin.OPTIN_INDEX, 0, -1)
    recent = list(recent)
    counts = {"opted_in": 0, "opted_out": 0}
    latest: list[dict] = []
    for phone in reversed(recent):  # newest first
        rec = await optin.get_record(phone)
        if not rec:
            continue
        counts[rec["status"]] += 1
        if len(latest) < limit:
            latest.append({"phone": phone, "status": rec["status"],
                           "source": rec["source"], "at": rec["at"]})
    return {"total": len(recent), **counts, "latest": latest}


@router.post("/optins")
async def set_optins(body: ConsentBatch, x_api_key: str | None = Header(default=None)) -> dict:
    """Only use opted_in for people who actually agreed to WhatsApp promotions."""
    _require_key(x_api_key)
    done, invalid = 0, []
    for raw in body.phones:
        if len(optin.normalize_phone(raw)) < 11:
            invalid.append(raw)
            continue
        fn = optin.record_optin if body.status == "opted_in" else optin.record_optout
        await fn(raw, body.source)
        done += 1
    return {"recorded": done, "invalid": invalid}


@router.post("/optins/sync-shopify")
async def sync_shopify(dry_run: bool = True, max_pages: int = Query(20, ge=1, le=100),
                       x_api_key: str | None = Header(default=None)) -> dict:
    _require_key(x_api_key)
    try:
        return await shopify_sync.sync_consent(max_pages=max_pages, dry_run=dry_run)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
