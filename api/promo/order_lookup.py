"""Read-only lookup of one Shopify order (tags, attributes, products) for inspecting test data."""
from __future__ import annotations

from ..common.shopify import shopify_gql
from . import optin

_QUERY = """
query PromoOrderLookup($q: String!) {
  orders(first: 1, query: $q) {
    nodes {
      id name createdAt tags note
      customAttributes { key value }
      lineItems(first: 20) { nodes { title quantity } }
      customer { id firstName phone smsMarketingConsent { marketingState consentUpdatedAt } }
    }
  }
}
"""


def _mask(phone: str | None) -> str | None:
    p = optin.normalize_phone(phone or "")
    return f"…{p[-4:]}" if len(p) >= 4 else None


async def lookup(order: str) -> dict | None:
    name = order if order.startswith("#") else f"#{order}"
    resp = await shopify_gql(_QUERY, {"q": f"name:{name}"})
    if resp.get("errors"):
        raise RuntimeError(f"Shopify GraphQL errors: {resp['errors']}")
    nodes = resp["data"]["orders"]["nodes"]
    if not nodes:
        return None
    o = nodes[0]
    c = o.get("customer") or {}
    return {
        "name": o["name"],
        "created_at": o["createdAt"],
        "tags": o["tags"],
        "note": o.get("note"),
        "attributes": {a["key"]: a["value"] for a in o.get("customAttributes") or []},
        "items": [{"title": i["title"], "quantity": i["quantity"]} for i in o["lineItems"]["nodes"]],
        "customer": {
            "id": c.get("id"),
            "first_name": c.get("firstName"),
            "phone_last4": _mask(c.get("phone")),
            "shopify_sms": (c.get("smsMarketingConsent") or {}).get("marketingState"),
        } if c else None,
    }
