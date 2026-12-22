"""
Import marketing consent from Shopify customers into promo:optin:*.

Only SMS consent is used. Shopify email consent says nothing about WhatsApp and is ignored.
Rules:
  SUBSCRIBED     -> opted_in   (source "shopify_sms")
  UNSUBSCRIBED   -> opted_out  (always honoured, source "shopify_sms")
  anything else  -> skipped (NOT_SUBSCRIBED, PENDING, INVALID, REDACTED)
  A local opt-out (e.g. the customer replied BAJA) is never undone by a Shopify SUBSCRIBED
  unless Shopify's consentUpdatedAt is newer than that opt-out.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from ..common.shopify import shopify_gql
from . import optin

_CUSTOMERS_QUERY = """
query PromoConsent($cursor: String) {
  customers(first: 100, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      phone
      defaultAddress { phone }
      smsMarketingConsent {
        marketingState
        marketingOptInLevel
        consentUpdatedAt
      }
    }
  }
}
"""


def _parse_ts(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None


async def fetch_customers(max_pages: int) -> tuple[list[dict], bool]:
    """Return (customers, truncated). truncated=True if more pages exist beyond max_pages."""
    nodes: list[dict] = []
    cursor: str | None = None
    for _ in range(max_pages):
        resp = await shopify_gql(_CUSTOMERS_QUERY, {"cursor": cursor})
        if resp.get("errors"):
            raise RuntimeError(f"Shopify GraphQL errors: {resp['errors']}")
        block = resp["data"]["customers"]
        nodes.extend(block["nodes"])
        if not block["pageInfo"]["hasNextPage"]:
            return nodes, False
        cursor = block["pageInfo"]["endCursor"]
    return nodes, True


async def sync_consent(max_pages: int = 20, dry_run: bool = True) -> dict[str, Any]:
    customers, truncated = await fetch_customers(max_pages)
    stats = {"customers": len(customers), "truncated": truncated, "dry_run": dry_run,
             "opted_in": 0, "opted_out": 0, "unchanged": 0, "kept_local_optout": 0,
             "skipped_no_consent": 0, "skipped_no_phone": 0}

    for c in customers:
        consent = c.get("smsMarketingConsent") or {}
        state = consent.get("marketingState")
        if state not in ("SUBSCRIBED", "UNSUBSCRIBED"):
            stats["skipped_no_consent"] += 1
            continue
        raw_phone = c.get("phone") or (c.get("defaultAddress") or {}).get("phone") or ""
        phone = optin.normalize_phone(raw_phone)
        if len(phone) < 11:  # needs country code + subscriber number
            stats["skipped_no_phone"] += 1
            continue

        want = "opted_in" if state == "SUBSCRIBED" else "opted_out"
        current = await optin.get_record(phone)
        if current and current["status"] == want:
            stats["unchanged"] += 1
            continue
        if want == "opted_in" and current and current["status"] == "opted_out":
            shop_ts = _parse_ts(consent.get("consentUpdatedAt"))
            local_ts = _parse_ts(current.get("at"))
            if not (shop_ts and local_ts and shop_ts > local_ts):
                stats["kept_local_optout"] += 1
                continue
        stats[want] += 1
        if not dry_run:
            if want == "opted_in":
                await optin.record_optin(phone, "shopify_sms")
            else:
                await optin.record_optout(phone, "shopify_sms")
    return stats
