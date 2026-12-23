"""
Promo admin API (curl-friendly). Auth: X-API-Key must equal PROMO_API_KEY, falling back to
ORDERS_API_KEY; if neither is set auth is disabled (same behaviour as the orders board).

  GET  /api/promo/optins                 Counts, plus the most recently changed records
  POST /api/promo/optins                 Record consent for phones you already have consent for
  POST /api/promo/optins/sync-shopify    Import Shopify SMS consent (dry_run=true by default)
  GET  /api/promo/customers              Pick test data: ?limit=50&sort=recent|top (needs an API key set)
  GET  /api/promo/schedule/preview       Reminders due in the next N days (stores nothing)
  GET  /api/promo/schedule/phone-audit   Evidence for the phone fallback: ?month=2026-11 (counts only, no personal data)
  POST /api/promo/schedule/pull          Same, and stores them as "scheduled" (sends nothing)
  GET  /api/promo/schedule               Stored reminders: ?status=scheduled|sent|cancelled
  POST /api/promo/schedule/cancel        ?order=%231001
  GET  /api/promo/cron/pull              For Vercel Cron: Authorization: Bearer $CRON_SECRET
  GET  /api/promo/cron/send              Vercel Cron: runs the send job (test/live/dry per env flags)
  GET  /api/promo/send/status            Mode, test numbers (last 4), cap, templates, warnings
  POST /api/promo/send/run               Run the send job now: ?dry_run=true|false&include_upcoming&limit&repeat_test
  GET  /api/promo/send/log               Send attempts for a day: ?day=2026-12-23
  GET  /api/promo/send/statuses          Did Meta deliver them? delivered/failed + error: ?day=&only_failed=true
  GET  /api/promo/order                  Inspect one order's tags/attributes/items: ?order=%231001
  GET  /api/promo/consent                Live check: ?order=%2321 | ?customer_id=gid://... | ?phone=...
  POST /api/promo/optins/retry-writeback Retry Shopify opt-outs that failed earlier
"""
from __future__ import annotations

import os
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field

from ..common.redis_client import get_redis
from datetime import date

from . import consent, delivery, optin, order_lookup, schedule, sender, shopify_sync, writeback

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
        if body.status == "opted_in":
            await optin.record_optin(raw, body.source)
        else:  # opt-outs are mirrored to Shopify like a WhatsApp BAJA
            await writeback.optout_with_writeback(raw, body.source)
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


@router.get("/consent")
async def check_consent(order: str | None = None, customer_id: str | None = None,
                        phone: str | None = None,
                        x_api_key: str | None = Header(default=None)) -> dict:
    _require_key(x_api_key)
    if not (order or customer_id or phone):
        raise HTTPException(status_code=422, detail="Pass order, customer_id or phone")
    try:
        return await consent.check(order=order, customer_id=customer_id, phone=phone)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/optins/retry-writeback")
async def retry_writeback(x_api_key: str | None = Header(default=None)) -> dict:
    _require_key(x_api_key)
    return await writeback.retry_pending()


@router.get("/customers")
async def list_customers(limit: int = Query(50, ge=1, le=100),
                         sort: Literal["recent", "top"] = "recent",
                         x_api_key: str | None = Header(default=None)) -> dict:
    """Returns customer names and phones, so unlike the other endpoints it refuses to run
    unless an API key is configured (PROMO_API_KEY or ORDERS_API_KEY)."""
    if not (os.getenv("PROMO_API_KEY") or os.getenv("ORDERS_API_KEY")):
        raise HTTPException(status_code=503, detail="Set PROMO_API_KEY before listing customers")
    _require_key(x_api_key)
    try:
        customers = await consent.list_customers(limit=limit, sort=sort)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"count": len(customers), "sort": sort, "customers": customers}


@router.get("/order")
async def get_order(order: str, x_api_key: str | None = Header(default=None)) -> dict:
    """Read-only. Shows only the customer's first name and the last 4 digits of their phone."""
    _require_key(x_api_key)
    try:
        found = await order_lookup.lookup(order)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    if found is None:
        raise HTTPException(status_code=404, detail="Order not found")
    return found


@router.get("/schedule/preview")
async def schedule_preview(days: int = Query(35, ge=1, le=120), scan: bool = False,
                           max_pages: int = Query(10, ge=1, le=50),
                           x_api_key: str | None = Header(default=None)) -> dict:
    _require_key(x_api_key)
    try:
        result = await schedule.build(days=days, scan=scan, max_pages=max_pages)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    result["entries"] = [schedule._public(e) for e in result["entries"]]
    return result


@router.post("/schedule/pull")
async def schedule_pull(days: int = Query(35, ge=1, le=120), scan: bool = False,
                        max_pages: int = Query(10, ge=1, le=50),
                        x_api_key: str | None = Header(default=None)) -> dict:
    _require_key(x_api_key)
    try:
        return await schedule.pull(days=days, scan=scan, max_pages=max_pages)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/schedule")
async def schedule_list(status: Literal["scheduled", "sent", "cancelled", "missed", "failed", "skipped_optout"] | None = None,
                        limit: int = Query(100, ge=1, le=500),
                        x_api_key: str | None = Header(default=None)) -> dict:
    _require_key(x_api_key)
    entries = await schedule.list_stored(status=status, limit=limit)
    return {"count": len(entries), "entries": entries}


@router.post("/schedule/cancel")
async def schedule_cancel(order: str, x_api_key: str | None = Header(default=None)) -> dict:
    _require_key(x_api_key)
    if not await schedule.cancel(order):
        raise HTTPException(status_code=404, detail="No scheduled reminder for that order")
    return {"cancelled": order}


def _require_cron(authorization: str | None) -> None:
    """Vercel Cron sends `Authorization: Bearer $CRON_SECRET`. Disabled until CRON_SECRET is set."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret:
        raise HTTPException(status_code=503, detail="Set CRON_SECRET to enable the cron endpoint")
    if authorization != f"Bearer {secret}":
        raise HTTPException(status_code=401, detail="Invalid cron secret")


@router.get("/cron/pull")
async def cron_pull(authorization: str | None = Header(default=None)) -> dict:
    _require_cron(authorization)
    try:
        result = await schedule.pull()
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"counts": result["counts"], "stored": result["stored"], "truncated": result["truncated"]}


@router.get("/cron/send")
async def cron_send(authorization: str | None = Header(default=None)) -> dict:
    _require_cron(authorization)
    return await sender.run()


@router.get("/send/status")
async def send_status(x_api_key: str | None = Header(default=None)) -> dict:
    _require_key(x_api_key)
    return await sender.status()


@router.post("/send/run")
async def send_run(dry_run: bool = False, include_upcoming: bool | None = None,
                   limit: int | None = Query(None, ge=0, le=500), repeat_test: bool = False,
                   x_api_key: str | None = Header(default=None)) -> dict:
    _require_key(x_api_key)
    return await sender.run(dry_run=dry_run, include_upcoming=include_upcoming, limit=limit,
                            repeat_test=repeat_test)


@router.get("/send/statuses")
async def send_statuses(day: date | None = None, only_failed: bool = False,
                        x_api_key: str | None = Header(default=None)) -> dict:
    _require_key(x_api_key)
    rows = await delivery.read(day, only_failed=only_failed)
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"counts": counts, "rows": rows}


@router.get("/send/log")
async def send_log(day: date | None = None, x_api_key: str | None = Header(default=None)) -> dict:
    _require_key(x_api_key)
    rows = await sender.read_log(day)
    return {"count": len(rows), "rows": rows}


@router.get("/schedule/phone-audit")
async def schedule_phone_audit(days: int = Query(35, ge=1, le=120),
                               month: str | None = Query(None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
                               max_pages: int = Query(10, ge=1, le=50),
                               limit: int = Query(30, ge=1, le=100),
                               x_api_key: str | None = Header(default=None)) -> dict:
    _require_key(x_api_key)
    try:
        return await schedule.phone_audit(days=days, max_pages=max_pages, limit=limit, month=month)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
