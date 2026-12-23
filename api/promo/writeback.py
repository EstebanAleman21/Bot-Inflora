"""
Write a WhatsApp opt-out back to Shopify (customer SMS marketing -> UNSUBSCRIBED).

Needs the Shopify app scope `write_customers`. If Shopify rejects the call, the opt-out is
queued in Redis (promo:writeback:pending) and retried via POST /api/promo/optins/retry-writeback.
The local opt-out is always recorded first, so a Shopify failure never blocks a STOP.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from ..common.redis_client import get_redis
from ..common.shopify import shopify_gql
from . import optin
from .config import PREFIX

log = logging.getLogger(__name__)

PENDING_KEY = PREFIX + "writeback:pending"   # list of JSON {"phone", "at"}

_FIND_BY_PHONE = """
query PromoFindCustomers($q: String!) {
  customers(first: 5, query: $q) { nodes { id } }
}
"""

_UNSUBSCRIBE = """
mutation PromoSmsUnsubscribe($input: CustomerSmsMarketingConsentUpdateInput!) {
  customerSmsMarketingConsentUpdate(input: $input) {
    customer { id smsMarketingConsent { marketingState consentUpdatedAt } }
    userErrors { field message }
  }
}
"""


def phone_variants(phone: str) -> list[str]:
    """E.164 forms Shopify might hold for a canonical phone (Mexico: +52… and legacy +521…)."""
    p = optin.normalize_phone(phone)
    out = [f"+{p}"]
    if p.startswith("52") and len(p) == 12:
        out.append(f"+521{p[2:]}")
    return out


async def find_customer_ids(phone: str) -> list[str]:
    ids: list[str] = []
    for variant in phone_variants(phone):
        resp = await shopify_gql(_FIND_BY_PHONE, {"q": f"phone:{variant}"})
        if resp.get("errors"):
            raise RuntimeError(f"Shopify GraphQL errors: {resp['errors']}")
        for n in resp["data"]["customers"]["nodes"]:
            if n["id"] not in ids:
                ids.append(n["id"])
    return ids


async def unsubscribe_in_shopify(phone: str) -> dict:
    """Set every Shopify customer with this phone to SMS UNSUBSCRIBED.

    Returns {"customers": n, "updated": n}. Raises RuntimeError on Shopify errors.
    """
    ids = await find_customer_ids(phone)
    now = datetime.now(timezone.utc).isoformat()
    updated = 0
    for cid in ids:
        resp = await shopify_gql(_UNSUBSCRIBE, {"input": {
            "customerId": cid,
            "smsMarketingConsent": {"marketingState": "UNSUBSCRIBED", "consentUpdatedAt": now},
        }})
        if resp.get("errors"):
            raise RuntimeError(f"Shopify GraphQL errors: {resp['errors']}")
        errs = resp["data"]["customerSmsMarketingConsentUpdate"]["userErrors"]
        if errs:
            raise RuntimeError(f"Shopify userErrors for {cid}: {errs}")
        updated += 1
    return {"customers": len(ids), "updated": updated}


async def optout_with_writeback(phone: str, source: str) -> dict:
    """Record the opt-out locally, then mirror it to Shopify (queued for retry on failure)."""
    await optin.record_optout(phone, source)
    try:
        res = await unsubscribe_in_shopify(phone)
        return {"shopify": "ok", **res}
    except Exception as e:  # never let Shopify trouble break the opt-out
        log.exception("Shopify opt-out write-back failed for %s", optin.normalize_phone(phone))
        await get_redis().rpush(PENDING_KEY, json.dumps(
            {"phone": optin.normalize_phone(phone), "at": datetime.now(timezone.utc).isoformat()}))
        return {"shopify": "queued", "error": str(e)[:300]}


async def retry_pending(max_items: int = 50) -> dict:
    """Retry queued write-backs; items that fail again go back on the queue."""
    redis = get_redis()
    done, failed = 0, 0
    for _ in range(max_items):
        raw = await redis.lpop(PENDING_KEY)
        if raw is None:
            break
        item = json.loads(raw)
        try:
            await unsubscribe_in_shopify(item["phone"])
            done += 1
        except Exception:
            log.exception("Retry write-back failed for %s", item["phone"])
            await redis.rpush(PENDING_KEY, raw)
            failed += 1
            break  # same error is likely for the rest; stop and report
    remaining = await redis.llen(PENDING_KEY)
    return {"retried_ok": done, "failed": failed, "remaining": remaining}
