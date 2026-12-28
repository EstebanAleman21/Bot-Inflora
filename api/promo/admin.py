"""
Promo admin API (curl-friendly). Auth: X-API-Key must equal PROMO_API_KEY, falling back to
ORDERS_API_KEY, or an admin login. With AUTH_REQUIRED off and neither key set, it is open.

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

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field

from ..auth.deps import auth_required, guard
from ..common import supabase
from ..common.redis_client import get_redis
from ..dashboard import sync as dashboard_sync
from datetime import date

from . import consent, delivery, optin, order_lookup, schedule, sender, shopify_sync, writeback

router = APIRouter(prefix="/api/promo", tags=["promo-admin"])


def _api_key() -> str:
    return os.getenv("PROMO_API_KEY") or os.getenv("ORDERS_API_KEY", "")


# An admin login or the API key (see api/auth/deps.py). The cron routes use CRON_SECRET instead.
ACCESS = [Depends(guard("admin", api_key=_api_key))]


class ConsentBatch(BaseModel):
    phones: list[str] = Field(min_length=1, max_length=1000)
    status: Literal["opted_in", "opted_out"] = "opted_in"
    source: str = Field(min_length=1, max_length=64, description='e.g. "in_store", "import"')


@router.get("/optins", dependencies=ACCESS)
async def list_optins(limit: int = Query(20, ge=1, le=200)) -> dict:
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


@router.post("/optins", dependencies=ACCESS)
async def set_optins(body: ConsentBatch) -> dict:
    """Only use opted_in for people who actually agreed to WhatsApp promotions."""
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


@router.post("/optins/sync-shopify", dependencies=ACCESS)
async def sync_shopify(dry_run: bool = True, max_pages: int = Query(20, ge=1, le=100)) -> dict:
    try:
        return await shopify_sync.sync_consent(max_pages=max_pages, dry_run=dry_run)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/consent", dependencies=ACCESS)
async def check_consent(order: str | None = None, customer_id: str | None = None,
                        phone: str | None = None) -> dict:
    if not (order or customer_id or phone):
        raise HTTPException(status_code=422, detail="Pass order, customer_id or phone")
    try:
        return await consent.check(order=order, customer_id=customer_id, phone=phone)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/optins/retry-writeback", dependencies=ACCESS)
async def retry_writeback() -> dict:
    return await writeback.retry_pending()


@router.get("/customers", dependencies=ACCESS)
async def list_customers(limit: int = Query(50, ge=1, le=100),
                         sort: Literal["recent", "top"] = "recent") -> dict:
    """Returns customer names and phones, so unlike the other endpoints it refuses to run
    unless access is restricted (AUTH_REQUIRED, PROMO_API_KEY or ORDERS_API_KEY)."""
    if not (auth_required() or _api_key()):
        raise HTTPException(status_code=503, detail="Set PROMO_API_KEY before listing customers")
    try:
        customers = await consent.list_customers(limit=limit, sort=sort)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"count": len(customers), "sort": sort, "customers": customers}


@router.get("/order", dependencies=ACCESS)
async def get_order(order: str) -> dict:
    """Read-only. Shows only the customer's first name and the last 4 digits of their phone."""
    try:
        found = await order_lookup.lookup(order)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    if found is None:
        raise HTTPException(status_code=404, detail="Order not found")
    return found


@router.get("/schedule/preview", dependencies=ACCESS)
async def schedule_preview(days: int = Query(35, ge=1, le=120), scan: bool = False,
                           max_pages: int = Query(10, ge=1, le=50)) -> dict:
    try:
        result = await schedule.build(days=days, scan=scan, max_pages=max_pages)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    result["entries"] = [schedule._public(e) for e in result["entries"]]
    return result


@router.post("/schedule/pull", dependencies=ACCESS)
async def schedule_pull(days: int = Query(35, ge=1, le=120), scan: bool = False,
                        max_pages: int = Query(10, ge=1, le=50)) -> dict:
    try:
        return await schedule.pull(days=days, scan=scan, max_pages=max_pages)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/schedule", dependencies=ACCESS)
async def schedule_list(status: Literal["scheduled", "sent", "cancelled", "missed", "failed", "skipped_optout"] | None = None,
                        limit: int = Query(100, ge=1, le=500)) -> dict:
    entries = await schedule.list_stored(status=status, limit=limit)
    return {"count": len(entries), "entries": entries}


@router.post("/schedule/cancel", dependencies=ACCESS)
async def schedule_cancel(order: str) -> dict:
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
    if supabase.configured():   # save history before the Redis logs expire, even if nobody opens the dashboard
        await dashboard_sync.run()
    return {"counts": result["counts"], "stored": result["stored"], "truncated": result["truncated"]}


@router.get("/cron/send")
async def cron_send(authorization: str | None = Header(default=None)) -> dict:
    _require_cron(authorization)
    return await sender.run()


@router.get("/send/status", dependencies=ACCESS)
async def send_status() -> dict:
    return await sender.status()


@router.post("/send/run", dependencies=ACCESS)
async def send_run(dry_run: bool = False, include_upcoming: bool | None = None,
                   limit: int | None = Query(None, ge=0, le=500), repeat_test: bool = False) -> dict:
    return await sender.run(dry_run=dry_run, include_upcoming=include_upcoming, limit=limit,
                            repeat_test=repeat_test)


@router.get("/send/statuses", dependencies=ACCESS)
async def send_statuses(day: date | None = None, only_failed: bool = False) -> dict:
    rows = await delivery.read(day, only_failed=only_failed)
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"counts": counts, "rows": rows}


@router.get("/send/log", dependencies=ACCESS)
async def send_log(day: date | None = None) -> dict:
    rows = await sender.read_log(day)
    return {"count": len(rows), "rows": rows}


@router.get("/schedule/phone-audit", dependencies=ACCESS)
async def schedule_phone_audit(days: int = Query(35, ge=1, le=120),
                               month: str | None = Query(None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
                               max_pages: int = Query(10, ge=1, le=50),
                               limit: int = Query(30, ge=1, le=100)) -> dict:
    try:
        return await schedule.phone_audit(days=days, max_pages=max_pages, limit=limit, month=month)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
