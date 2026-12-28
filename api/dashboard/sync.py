"""Copies Shopify orders and the promo logs into Supabase.

Incremental and time-boxed: each call picks up where the last one stopped, so a first run that does
not fit in one serverless request reports complete=False and is simply called again.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from datetime import datetime, timedelta, timezone

from ..attendance.hours import local_day, parse
from ..common.redis_client import get_redis
from ..common.shopify import shopify_gql
from ..promo import delivery, occasions, optin, schedule, sender
from . import store

log = logging.getLogger(__name__)

SHOPIFY_DAYS = 60     # what the Shopify app may read without read_all_orders
TIME_BUDGET = 7.0     # seconds

_QUERY = """
query DashboardOrders($q: String!, $cursor: String) {
  orders(first: 50, after: $cursor, query: $q, sortKey: UPDATED_AT) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id name createdAt updatedAt cancelledAt test tags displayFinancialStatus
      currentTotalPriceSet { shopMoney { amount } }
      customer { id phone numberOfOrders }
      shippingAddress { city }
      lineItems(first: 10) { nodes { title quantity } }
    }
  }
}
"""


def phone_hash(raw: str | None) -> str | None:
    phone = optin.normalize_phone(raw or "")
    return hashlib.sha256(phone.encode()).hexdigest() if phone else None


def _title(text: str) -> str:
    return " ".join(w.capitalize() for w in text.split())


def order_row(node: dict) -> dict:
    status = (node.get("displayFinancialStatus") or "").upper()
    payment = ("paid" if status in ("PAID", "PARTIALLY_REFUNDED") else "refunded" if status == "REFUNDED"
               else "pending" if status in ("PENDING", "AUTHORIZED", "PARTIALLY_PAID") else "other")
    customer = node.get("customer") or {}
    values = occasions.occasion_values(node.get("tags") or [])
    return {
        "id": node["id"], "name": node.get("name") or "", "created_at": node["createdAt"],
        "day": local_day(node["createdAt"]).isoformat(),
        "total": float(((node.get("currentTotalPriceSet") or {}).get("shopMoney") or {}).get("amount") or 0),
        "payment": payment, "cancelled": bool(node.get("cancelledAt")),
        "occasion": _title(values[0]) if values else "",
        "zone": _title(occasions.normalize((node.get("shippingAddress") or {}).get("city") or "")),
        "products": [{"title": i.get("title") or "", "quantity": i.get("quantity") or 0}
                     for i in (node.get("lineItems") or {}).get("nodes") or []],
        "customer_id": customer.get("id"), "is_returning": int(customer.get("numberOfOrders") or 0) > 1,
        "phone_hash": phone_hash(customer.get("phone")),
    }


async def sync_orders(budget: float = TIME_BUDGET) -> dict:
    state = await store.get_state()
    since = state.get("orders_since")
    if not since:
        start = datetime.now(timezone.utc) - timedelta(days=SHOPIFY_DAYS)
        since = start.strftime("%Y-%m-%dT%H:%M:%SZ")
        await store.set_state(history_from=local_day(since).isoformat())
    started, cursor, count = time.monotonic(), None, 0
    while True:
        variables = {"q": f"updated_at:>='{since}'", **({"cursor": cursor} if cursor else {})}
        resp = await shopify_gql(_QUERY, variables)
        if resp.get("errors"):   # GraphQL answers HTTP 200 even for a bad query
            raise RuntimeError(f"Shopify GraphQL errors: {resp['errors']}")
        data = (resp.get("data") or {}).get("orders") or {}
        nodes = data.get("nodes") or []
        rows = [order_row(n) for n in nodes if not n.get("test")]
        if rows:
            await store.upsert("order_facts", rows, "id")
        count += len(rows)
        if nodes:   # saved after every page, so an interrupted run loses nothing
            await store.set_state(orders_since=parse(nodes[-1]["updatedAt"]).strftime("%Y-%m-%dT%H:%M:%SZ"))
        page = data.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            await store.set_state(orders_synced_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
            return {"orders": count, "complete": True}
        if time.monotonic() - started > budget:
            return {"orders": count, "complete": False}
        cursor = page.get("endCursor")


async def _lines(prefix: str, days: list) -> list[dict]:
    redis = get_redis()
    lists = await asyncio.gather(*(redis.lrange(prefix + d.isoformat(), 0, -1) for d in days))
    return [json.loads(r) if isinstance(r, (str, bytes)) else r for rows in lists for r in rows or []]


async def sync_promo() -> dict:
    today = schedule.local_today()
    state = await store.get_state()
    last = state.get("promo_day")
    since = datetime.fromisoformat(last).date() - timedelta(days=1) if last else today - timedelta(days=89)
    days = [today - timedelta(days=n) for n in range((today - max(since, today - timedelta(days=89))).days + 1)]

    redis = get_redis()
    messages = []
    for row in await _lines(sender.LOG, days):
        if row.get("mode") != "live" or not row.get("ok") or not row.get("wamid"):
            continue   # test sends go to our own phones
        raw = await redis.get(schedule.ENTRY + schedule._digits(row.get("order") or ""))
        entry = json.loads(raw) if raw else {}
        messages.append({"wamid": row["wamid"], "order_name": row.get("order") or "", "occasion": row.get("occasion") or "",
                         "template": row.get("template") or "", "sent_at": row["ts"], "day": local_day(row["ts"]).isoformat(),
                         "customer_id": entry.get("customer_id"), "phone_hash": phone_hash(entry.get("phone"))})
    if messages:
        await store.upsert("promo_messages", list({m["wamid"]: m for m in messages}.values()), "wamid")

    statuses = {}
    for row in await _lines(delivery.STATUS_LOG, [d for d in days if (today - d).days < 30]):
        if row.get("id") and row.get("status"):
            statuses[(row["id"], row["status"])] = {"wamid": row["id"], "status": row["status"], "at": row["ts"]}
    if statuses:
        await store.upsert("promo_statuses", list(statuses.values()), "wamid,status")
    await store.set_state(promo_day=today.isoformat())
    return {"messages": len(messages), "statuses": len(statuses)}


async def run() -> dict:
    """Never raises: each half reports its own error."""
    out: dict = {"complete": True, "errors": []}
    for name, job in (("promo", sync_promo), ("orders", sync_orders)):
        try:
            result = await job()
            out[name] = result
            out["complete"] = out["complete"] and result.get("complete", True)
        except Exception as exc:
            log.exception("dashboard %s sync failed", name)
            out["errors"].append(name)
    return out
