"""Admin dashboard.

  POST /dashboard/sync                 copy new Shopify orders and promo logs (call again while complete=false)
  GET  /dashboard?from&to&occasion&zone&payment
  GET  /dashboard/export.csv           the orders behind the numbers, same filters
"""
from __future__ import annotations

import csv
import io
import json
import logging
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from .. import orders as board
from ..attendance.hours import TZ, add_hours, monday
from ..auth.deps import User, current_user
from ..common.redis_client import get_redis
from ..common.supabase import SupabaseError
from ..promo import optin, schedule
from . import metrics, store, sync

log = logging.getLogger(__name__)
router = APIRouter(prefix="/dashboard", tags=["dashboard"])


async def admin(user: User = Depends(current_user)) -> User:
    """Always a signed-in admin, whatever AUTH_REQUIRED says: these are business figures."""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Your role cannot do this")
    return user


MAX_DAYS = 366


class Filters:
    def __init__(self, start: date = Query(alias="from"), end: date = Query(alias="to"),
                 occasion: str = "", zone: str = "", payment: Optional[Literal["paid", "pending", "refunded"]] = None):
        if end < start or (end - start).days >= MAX_DAYS:
            raise HTTPException(422, "Invalid date range")
        self.start, self.end = start, end
        self.where = {"occasion": occasion, "zone": zone, "payment": payment or ""}


async def _orders(start: date, end: date) -> list[dict]:
    return await store.select_all("order_facts", [("select", "*"), ("day", f"gte.{start}"), ("day", f"lte.{end}")], "created_at,id")


async def _promo(f: Filters) -> dict:
    messages = await store.select_all("promo_messages", [("select", "*"), ("day", f"gte.{f.start}"), ("day", f"lte.{f.end}")], "sent_at,wamid")
    statuses = []
    ids = [m["wamid"] for m in messages]
    for i in range(0, len(ids), 100):
        quoted = ",".join(f'"{w}"' for w in ids[i:i + 100])
        statuses += await store.select_all("promo_statuses", [("select", "wamid,status"), ("wamid", f"in.({quoted})")], "wamid,status")
    after = await _orders(f.start, f.end + timedelta(days=metrics.ATTRIBUTION_DAYS))
    return metrics.promo(messages, statuses, after)


async def _audience() -> dict:
    redis = get_redis()
    phones = list(await redis.zrange(optin.OPTIN_INDEX, 0, -1))
    count: Counter = Counter()
    for i in range(0, len(phones), 200):
        for raw in await redis.mget(*[optin.OPTIN_KEY + str(p) for p in phones[i:i + 200]]):
            if raw:
                count[(json.loads(raw) if isinstance(raw, (str, bytes)) else raw)["status"]] += 1
    today = schedule.local_today()
    weeks = [0, 0, 0, 0]
    for e in await schedule.list_stored(status="scheduled", limit=2000):
        ahead = (date.fromisoformat(e["send_date"]) - monday(today)).days // 7
        if date.fromisoformat(e["send_date"]) >= today and ahead < 4:
            weeks[ahead] += 1
    return {"opted_in": count["opted_in"], "opted_out": count["opted_out"], "scheduled_weeks": weeks}


async def _operation(f: Filters) -> dict:
    today = schedule.local_today()
    low = min(f.start, today)
    high = max(f.end, today + timedelta(days=7))
    # The board indexes orders by delivery date (midnight UTC), falling back to the creation time.
    redis = get_redis()
    ids = await redis.zrangebyscore(board._ORDERS_ZSET,
                                    datetime(low.year, low.month, low.day, tzinfo=timezone.utc).timestamp(),
                                    datetime(high.year, high.month, high.day, 23, 59, 59, tzinfo=timezone.utc).timestamp())
    found: list[tuple[date, dict]] = []
    for i in range(0, len(ids), 200):
        for raw in await redis.mget(*[board._order_key(str(g)) for g in ids[i:i + 200]]):
            if raw:
                o = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
                ts = board._delivery_ts(board.Order(**o))
                stamp = datetime.fromtimestamp(ts, timezone.utc)
                # a stored delivery date is exactly midnight UTC; anything else is a creation time
                due = stamp.date() if (stamp.hour, stamp.minute, stamp.second) == (0, 0, 0) else stamp.astimezone(TZ).date()
                found.append((due, o))
    return metrics.operation(found, f.start, f.end, today)


async def _team() -> dict:
    today = schedule.local_today()
    since = datetime.combine(monday(today), datetime.min.time(), TZ).isoformat()
    rows = await store.select_all("attendance", [("select", "user_id,check_in_at,check_out_at"), ("check_in_at", f"gte.{since}")], "check_in_at,user_id")
    on_shift = await store.select_all("attendance", [("select", "user_id"), ("check_out_at", "is.null")], "user_id")
    people = await store.select_all("profiles", [("select", "id"), ("active", "is.true")], "id")
    add_hours(rows)
    return {"on_shift": len(on_shift), "people": len(people),
            "week_minutes": sum(r["worked_minutes"] or 0 for r in rows),
            "extra_minutes": sum(r["extra_minutes"] or 0 for r in rows)}


@router.post("/sync")
async def sync_now(_: User = Depends(admin)) -> dict:
    return await sync.run()


@router.get("")
async def dashboard(f: Filters = Depends(), _: User = Depends(admin)) -> dict:
    length = f.end - f.start + timedelta(days=1)
    try:
        state = await store.get_state()
        rows = await _orders(f.start - length, f.end)
    except SupabaseError as exc:
        log.error("dashboard: %s", exc)
        raise HTTPException(503, "Data service unavailable")
    current = [o for o in rows if o["day"] >= f.start.isoformat()]
    shown = [o for o in current if metrics.matches(o, **f.where)]
    history_from = state.get("history_from")
    # A comparison against days we never copied would look like growth, so there is none.
    covered = history_from and (f.start - length).isoformat() >= history_from
    previous = metrics.totals([o for o in rows if o["day"] < f.start.isoformat() and metrics.matches(o, **f.where)]) if covered else None

    out: dict = {
        "totals": metrics.totals(shown), "previous": previous, **metrics.sales(shown, f.start, f.end),
        "options": {"occasions": sorted({o["occasion"] or metrics.NO_LABEL for o in current}),
                    "zones": sorted({o["zone"] or metrics.NO_LABEL for o in current})},
        "history_from": history_from, "synced_at": state.get("orders_synced_at"), "errors": [],
    }
    # One broken source leaves the rest of the page usable.
    for name, job in (("promo", _promo(f)), ("audience", _audience()), ("operation", _operation(f)), ("team", _team())):
        try:
            out[name] = await job
        except Exception:
            log.exception("dashboard %s failed", name)
            out[name] = None
            out["errors"].append(name)
    return out


@router.get("/export.csv")
async def export_csv(f: Filters = Depends(), _: User = Depends(admin)) -> Response:
    try:
        rows = await _orders(f.start, f.end)
    except SupabaseError:
        raise HTTPException(503, "Data service unavailable")

    def safe(value: object) -> str:   # spreadsheet apps run cells that start like formulas
        text = "" if value is None else str(value)
        return "'" + text if text[:1] in ("=", "+", "-", "@") else text

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Pedido", "Fecha", "Total", "Pago", "Cancelado", "Ocasión", "Zona", "Productos", "Cliente recurrente"])
    for o in rows:
        if metrics.matches(o, **f.where):
            writer.writerow([safe(x) for x in (
                o["name"], o["day"], o["total"], o["payment"], "sí" if o["cancelled"] else "no", o["occasion"], o["zone"],
                " | ".join(f"{p['quantity']}x {p['title']}" for p in o["products"] or []), "sí" if o["is_returning"] else "no")])
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="pedidos_{f.start}_{f.end}.csv"'})
