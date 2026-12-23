"""
Live "can we message this person?" check, evaluated at send time.

Default policy (PROMO_CONSENT_MODE=opt_out): sendable = we have a phone number and the person
has not opted out. Switch to PROMO_CONSENT_MODE=opt_in to require an explicit opt-in instead.

Two sources of explicit consent events:
  * Shopify  : customer.smsMarketingConsent  (SUBSCRIBED / UNSUBSCRIBED + consentUpdatedAt)
  * Local    : promo:optin:{phone} records we wrote ourselves (WhatsApp BAJA/ALTA, in-store
               sign-ups, imports).  Records with source "shopify_sms" are mirrors of Shopify
               and are ignored here, because Shopify is read live.
The most recent explicit event wins; no event at all means NOT sendable.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ..common.shopify import shopify_gql
from . import optin
from .config import consent_mode
from .shopify_sync import _parse_ts
from .writeback import find_customer_ids

_CONSENT_FIELDS = """
  id firstName phone
  defaultAddress { phone }
  smsMarketingConsent { marketingState marketingOptInLevel consentUpdatedAt }
"""

_ORDER_QUERY = f"""
query PromoOrderConsent($q: String!) {{
  orders(first: 1, query: $q) {{
    nodes {{ id name phone customer {{ {_CONSENT_FIELDS} }} }}
  }}
}}
"""

_CUSTOMER_QUERY = f"""
query PromoCustomerConsent($id: ID!) {{
  customer(id: $id) {{ {_CONSENT_FIELDS} }}
}}
"""

_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


def decide(shop_consent: dict | None, local: dict | None,
           mode: str | None = None) -> tuple[bool, str]:
    """Pure decision: (sendable, reason). Newest explicit event wins.

    With no explicit event at all: opt_out mode (default) allows sending ("no_objection"),
    opt_in mode refuses ("no_consent"). An explicit opt-out (WhatsApp BAJA, admin opt-out,
    or Shopify UNSUBSCRIBED) always blocks, in both modes, until a newer opt-in.
    Shopify's NOT_SUBSCRIBED / PENDING / null are NOT explicit events and are ignored.
    """
    mode = mode or consent_mode()
    events: list[tuple[datetime, str, str]] = []   # (when, "in"|"out", origin)
    state = (shop_consent or {}).get("marketingState")
    if state in ("SUBSCRIBED", "UNSUBSCRIBED"):
        when = _parse_ts((shop_consent or {}).get("consentUpdatedAt")) or _EPOCH
        events.append((when, "in" if state == "SUBSCRIBED" else "out", "shopify"))
    if local and local.get("source") != "shopify_sms":
        when = _parse_ts(local.get("at")) or _EPOCH
        events.append((when, "in" if local["status"] == "opted_in" else "out", "local"))
    if not events:
        return (True, "no_objection") if mode == "opt_out" else (False, "no_consent")
    # On a timestamp tie, "out" wins (sorted last).
    when, kind, origin = max(events, key=lambda e: (e[0], e[1] == "out"))
    if kind == "in":
        return True, f"opted_in_via_{origin}"
    return False, f"opted_out_via_{origin}"


async def _customer_by_phone(phone: str) -> dict | None:
    ids = await find_customer_ids(phone)
    if not ids:
        return None
    resp = await shopify_gql(_CUSTOMER_QUERY, {"id": ids[0]})
    return (resp.get("data") or {}).get("customer")


async def check(order: str | None = None, customer_id: str | None = None,
                phone: str | None = None) -> dict[str, Any]:
    """Resolve the customer from an order name (e.g. "#21"), a customer GID or a phone."""
    customer: dict | None = None
    order_phone = ""
    if order:
        name = order if order.startswith("#") else f"#{order}"
        resp = await shopify_gql(_ORDER_QUERY, {"q": f"name:{name}"})
        if resp.get("errors"):
            raise RuntimeError(f"Shopify GraphQL errors: {resp['errors']}")
        nodes = resp["data"]["orders"]["nodes"]
        if not nodes:
            return {"sendable": False, "reason": "order_not_found"}
        customer, order_phone = nodes[0].get("customer"), nodes[0].get("phone") or ""
    elif customer_id:
        resp = await shopify_gql(_CUSTOMER_QUERY, {"id": customer_id})
        if resp.get("errors"):
            raise RuntimeError(f"Shopify GraphQL errors: {resp['errors']}")
        customer = (resp.get("data") or {}).get("customer")
    elif phone:
        customer = await _customer_by_phone(phone)
        order_phone = phone
    else:
        raise ValueError("pass order, customer_id or phone")

    raw_phone = ((customer or {}).get("phone")
                 or ((customer or {}).get("defaultAddress") or {}).get("phone")
                 or order_phone)
    canon = optin.normalize_phone(raw_phone)
    if len(canon) < 11:
        return {"sendable": False, "reason": "no_phone", "customer_id": (customer or {}).get("id")}

    shop = (customer or {}).get("smsMarketingConsent")
    local = await optin.get_record(canon)
    sendable, reason = decide(shop, local)
    return {"sendable": sendable, "reason": reason, "phone": canon,
            "customer_id": (customer or {}).get("id"),
            "first_name": (customer or {}).get("firstName"),
            "shopify_state": (shop or {}).get("marketingState"),
            "local_status": local["status"] if local else None}


_LIST_QUERY = """
query PromoListCustomers($first: Int!, $sortKey: CustomerSortKeys!) {
  customers(first: $first, sortKey: $sortKey, reverse: true) {
    nodes {
      id firstName lastName phone createdAt numberOfOrders
      amountSpent { amount currencyCode }
      defaultAddress { phone }
      smsMarketingConsent { marketingState marketingOptInLevel consentUpdatedAt }
      orders(first: 1, sortKey: CREATED_AT, reverse: true) { nodes { name tags } }
    }
  }
}
"""

_SORT_KEYS = {"recent": "CREATED_AT", "top": "TOTAL_SPENT"}


async def list_customers(limit: int = 50, sort: str = "recent") -> list[dict]:
    """Customers with their consent state and latest order, for picking test data."""
    resp = await shopify_gql(_LIST_QUERY, {"first": limit, "sortKey": _SORT_KEYS[sort]})
    if resp.get("errors"):
        raise RuntimeError(f"Shopify GraphQL errors: {resp['errors']}")
    out = []
    for c in resp["data"]["customers"]["nodes"]:
        phone = optin.normalize_phone(c.get("phone") or (c.get("defaultAddress") or {}).get("phone") or "")
        shop = c.get("smsMarketingConsent")
        sendable, reason = decide(shop, await optin.get_record(phone) if phone else None)
        last = ((c.get("orders") or {}).get("nodes") or [None])[0]
        out.append({
            "customer_id": c["id"],
            "name": f"{c.get('firstName') or ''} {c.get('lastName') or ''}".strip(),
            "phone": phone or None,
            "created_at": c.get("createdAt"),
            "orders": c.get("numberOfOrders"),
            "spent": c.get("amountSpent"),
            "last_order": last["name"] if last else None,
            "last_order_tags": last["tags"] if last else [],
            "shopify_sms": (shop or {}).get("marketingState"),
            "sendable": sendable and bool(phone),
            "reason": reason if phone else "no_phone",
        })
    return out
