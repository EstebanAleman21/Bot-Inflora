"""
Occasion reminder schedule (cumpleaños / aniversario).

pull   : finds orders tagged "ocasion: cumpleaños|cumpleanos|aniversario" whose delivery date was
         ~1 year ago and whose reminder falls in the next N days; stores them as "scheduled".
         Safe to run as often as you like (idempotent). SENDS NOTHING.
preview: same computation, stores nothing.

Who gets scheduled: the order's CUSTOMER (the buyer). Their phone is taken, in order, from the
customer profile, the order's contact phone, then the billing address. The shipping-address phone
is the recipient's and is never used, and an order/billing phone that equals the shipping phone is
rejected as probably the recipient's.

Redis layout
  promo:sched:{order number}      JSON entry  {status: scheduled|sent|cancelled, ...}
  promo:sched:index               zset  member = order number, score = send date (UTC midnight)
  promo:sched:cust:{cid|phone:N}:{occasion}   JSON [{"order","send"}]: a buyer gets at most one reminder per
                                      occasion within DEDUPE_DAYS (works across the new-year boundary)
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any

from ..common.redis_client import get_redis
from ..common.shopify import shopify_gql
from . import consent, occasions, optin
from .config import PREFIX

ENTRY = PREFIX + "sched:"
INDEX = PREFIX + "sched:index"
MARKER = PREFIX + "sched:cust:"

_QUERY = """
query PromoScheduleOrders($q: String!, $cursor: String) {
  orders(first: 100, after: $cursor, query: $q, sortKey: CREATED_AT) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id name createdAt tags phone
      billingAddress { phone firstName }
      shippingAddress { phone firstName }
      customAttributes { key value }
      customer { id firstName phone smsMarketingConsent { marketingState consentUpdatedAt } }
    }
  }
}
"""

DEDUPE_DAYS = 30
CREATED_LOOKBACK_DAYS = 90   # orders are often placed weeks before their delivery date


def local_today() -> date:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Monterrey")).date()
    except Exception:
        return (datetime.now(timezone.utc) - timedelta(hours=6)).date()


def phone_fallback_enabled() -> bool:
    """On by default: the order/billing phone stands in for a missing customer phone.
    PROMO_PHONE_FALLBACK=off disables it. Evidence: GET /api/promo/schedule/phone-audit?month=YYYY-MM"""
    return os.getenv("PROMO_PHONE_FALLBACK", "on").strip().lower() not in ("off", "false", "0", "no")


def _first_word(name: str | None) -> str:
    w = occasions.normalize(name or "").split(" ")[0] if name and name.strip() else ""
    return w


def billing_is_buyers(o: dict) -> bool:
    """The billing address is in the buyer's name (first word of the first names match)."""
    buyer = _first_word((o.get("customer") or {}).get("firstName"))
    billing = _first_word((o.get("billingAddress") or {}).get("firstName"))
    return bool(buyer) and buyer == billing


def pick_phone(o: dict, fallback: bool | None = None) -> tuple[str, str]:
    """(canonical phone, source) of the BUYER, or ("", reason).

    reason: no_phone | recipient_phone | billing_unverified.
    Customer profile phone first. With the fallback on: the order's contact phone (in the March-Nov
    data it always matched the buyer), then the billing phone, but only if it differs from the
    shipping phone AND the billing address is in the buyer's name (in the data, 94% of billing phones
    were the recipient's, because checkout copies the shipping address into billing).
    """
    if fallback is None:
        fallback = phone_fallback_enabled()
    c = o.get("customer") or {}
    ship = optin.normalize_phone((o.get("shippingAddress") or {}).get("phone") or "")
    candidates = [("customer", c.get("phone"))]
    if fallback:
        candidates += [("order", o.get("phone")), ("billing", (o.get("billingAddress") or {}).get("phone"))]
    saw_recipient = saw_unverified = False
    for source, raw in candidates:
        p = optin.normalize_phone(raw or "")
        if len(p) < 11:
            continue
        if source != "customer" and ship and p == ship:
            saw_recipient = True   # the fallback phone is the delivery contact, not the buyer
            continue
        if source == "billing" and not billing_is_buyers(o):
            saw_unverified = True  # can't show the billing address belongs to the buyer
            continue
        return p, source
    return "", ("recipient_phone" if saw_recipient else "billing_unverified" if saw_unverified else "no_phone")


def _marker_keys(e: dict) -> list[str]:
    """Buyer identity markers: the customer profile AND the phone number."""
    return [f"{MARKER}{e['customer_id'].rsplit('/', 1)[-1]}:{e['occasion']}",
            f"{MARKER}phone:{e['phone']}:{e['occasion']}"]


def _digits(order_name: str) -> str:
    return order_name.lstrip("#")


def _score(d: date) -> float:
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()


async def _fetch(q: str, max_pages: int) -> tuple[list[dict], bool]:
    nodes: list[dict] = []
    cursor: str | None = None
    for _ in range(max_pages):
        resp = await shopify_gql(_QUERY, {"q": q, "cursor": cursor})
        if resp.get("errors"):
            raise RuntimeError(f"Shopify GraphQL errors: {resp['errors']}")
        block = resp["data"]["orders"]
        nodes.extend(block["nodes"])
        if not block["pageInfo"]["hasNextPage"]:
            return nodes, False
        cursor = block["pageInfo"]["endCursor"]
    return nodes, True


def _search_query(created_from: date, created_to: date, scan: bool) -> str:
    q = f"created_at:>={created_from.isoformat()} created_at:<={created_to.isoformat()}"
    if not scan:
        tags = " OR ".join(f'tag:"{t}"' for t in occasions.SEARCH_TAGS)
        q += f" ({tags})"
    return q


async def build(days: int = 35, scan: bool = False, max_pages: int = 10,
                today: date | None = None) -> dict[str, Any]:
    """Compute the schedule for reminders due in [today, today + days]. Stores nothing.

    scan=True skips the tag filter (heavier): it reads every order in the date window and also
    reports which other "ocasion:" values exist, to spot misspelled tags.
    """
    today = today or local_today()
    last_send = today + timedelta(days=days)
    d_start = occasions.add_years(today + timedelta(days=occasions.SEND_DAYS_BEFORE), -1)
    d_end = occasions.add_years(last_send + timedelta(days=occasions.SEND_DAYS_BEFORE), -1)
    created_from = d_start - timedelta(days=CREATED_LOOKBACK_DAYS)
    created_to = d_end + timedelta(days=1)

    orders, truncated = await _fetch(_search_query(created_from, created_to, scan), max_pages)

    counts = {k: 0 for k in ("scheduled", "outside_window", "no_customer", "no_phone",
                             "recipient_phone", "billing_unverified", "no_name", "opted_out", "duplicate_customer",
                             "no_phone_but_fallback_would_find_one")}
    other: dict[str, int] = {}
    candidates: list[dict] = []
    # Order numbers behind the phone counts, so they can be opened in the Shopify admin.
    phone_orders: dict[str, list[str]] = {"recipient_phone": [], "billing_unverified": [], "no_phone": [],
                                          "no_phone_but_fallback_would_find_one": []}

    for o in orders:
        occasion, unknown = occasions.classify_tags(o["tags"])
        if occasion is None:
            for v in unknown:
                other[v] = other.get(v, 0) + 1
            continue
        attrs = {a["key"]: a["value"] for a in o.get("customAttributes") or []}
        dd, dd_src = occasions.delivery_date(attrs, o["tags"], o["createdAt"])
        if dd is None:
            counts["outside_window"] += 1
            continue
        sd = occasions.send_date(dd)
        if not (today <= sd <= last_send):
            counts["outside_window"] += 1
            continue
        c = o.get("customer")
        if not c:
            counts["no_customer"] += 1
            continue
        phone, phone_source = pick_phone(o)
        if not phone:
            counts[phone_source] += 1
            phone_orders[phone_source].append(o["name"])
            if not phone_fallback_enabled() and pick_phone(o, fallback=True)[0]:
                counts["no_phone_but_fallback_would_find_one"] += 1   # informational
                phone_orders["no_phone_but_fallback_would_find_one"].append(o["name"])
            continue
        name = occasions.clean_first_name(c.get("firstName"))
        if not name:
            counts["no_name"] += 1
            continue
        local = await optin.get_record(phone)
        sendable, reason = consent.decide(c.get("smsMarketingConsent"), local)
        if not sendable:
            counts["opted_out"] += 1
            continue
        candidates.append({
            "order": o["name"], "customer_id": c["id"], "first_name": name, "phone": phone,
            "occasion": occasion, "phone_source": phone_source, "delivery_date": dd.isoformat(), "delivery_date_source": dd_src,
            "send_date": sd.isoformat(), "status": "scheduled",
        })

    candidates.sort(key=lambda e: (e["send_date"], e["order"]))
    kept: dict[tuple[str, str, str], list[date]] = {}
    entries: list[dict] = []
    for e in candidates:
        # same buyer, whether found by customer profile or by phone number
        keys = [("cust", e["customer_id"], e["occasion"]), ("phone", e["phone"], e["occasion"])]
        sd = date.fromisoformat(e["send_date"])
        if any(abs((sd - other).days) <= DEDUPE_DAYS for k in keys for other in kept.get(k, [])):
            counts["duplicate_customer"] += 1
            continue
        for k in keys:
            kept.setdefault(k, []).append(sd)
        entries.append(e)
    counts["scheduled"] = len(entries)
    entries.sort(key=lambda e: (e["send_date"], e["order"]))
    for src in ("customer", "order", "billing"):
        counts[f"phone_from_{src}"] = sum(e["phone_source"] == src for e in entries)
    order_lists = {"phone_from_order": [e["order"] for e in entries if e["phone_source"] == "order"],
                   "phone_from_billing": [e["order"] for e in entries if e["phone_source"] == "billing"],
                   **phone_orders}
    return {"today": today.isoformat(), "days": days, "scan": scan, "scanned_orders": len(orders),
            "truncated": truncated, "counts": counts, "orders": order_lists,
            "other_occasions": other, "entries": entries}


def _public(e: dict) -> dict:
    """Entry without the full phone number (last 4 digits only)."""
    out = {k: v for k, v in e.items() if k != "phone"}
    out["phone_last4"] = e["phone"][-4:] if e.get("phone") else None
    return out


async def pull(days: int = 35, scan: bool = False, max_pages: int = 10,
               today: date | None = None) -> dict[str, Any]:
    """build() + store. Existing sent/cancelled entries are never touched."""
    result = await build(days=days, scan=scan, max_pages=max_pages, today=today)
    redis = get_redis()
    saved = kept = dup = 0
    for e in result["entries"]:
        order = _digits(e["order"])
        existing = await redis.get(ENTRY + order)
        if existing and json.loads(existing)["status"] != "scheduled":
            kept += 1
            continue
        sd = date.fromisoformat(e["send_date"])
        held_by_marker = {}
        for mk in _marker_keys(e):
            held = json.loads(await redis.get(mk) or "[]")
            held_by_marker[mk] = [h for h in held if h["order"] != order]
        if any(abs((sd - date.fromisoformat(h["send"])).days) <= DEDUPE_DAYS
               for others in held_by_marker.values() for h in others):
            dup += 1   # the same buyer (profile or phone) already holds a reminder around that time
            continue
        for mk, others in held_by_marker.items():
            await redis.set(mk, json.dumps(others + [{"order": order, "send": e["send_date"]}]),
                            ex=800 * 86400)
        await redis.set(ENTRY + order, json.dumps(e))
        await redis.zadd(INDEX, {order: _score(date.fromisoformat(e["send_date"]))})
        saved += 1
    result["stored"] = {"saved": saved, "kept_existing": kept, "duplicate_of_earlier_run": dup}
    result["entries"] = [_public(e) for e in result["entries"]]
    return result


async def list_stored(status: str | None = None, limit: int = 100) -> list[dict]:
    redis = get_redis()
    out: list[dict] = []
    for order in await redis.zrange(INDEX, 0, -1):
        raw = await redis.get(ENTRY + order)
        if not raw:
            continue
        e = json.loads(raw)
        if status and e["status"] != status:
            continue
        out.append(_public(e))
        if len(out) >= limit:
            break
    return out


async def cancel(order: str) -> bool:
    redis = get_redis()
    key = ENTRY + _digits(order)
    raw = await redis.get(key)
    if not raw:
        return False
    e = json.loads(raw)
    if e["status"] == "scheduled":
        e["status"] = "cancelled"
        await redis.set(key, json.dumps(e))
        # free the buyer's slot so another order of theirs can take the reminder
        for mk in _marker_keys(e):
            held = json.loads(await redis.get(mk) or "[]")
            await redis.set(mk, json.dumps([h for h in held if h["order"] != _digits(order)]), ex=800 * 86400)
    return True


def _l4(raw: str | None) -> str | None:
    p = optin.normalize_phone(raw or "")
    return p[-4:] if len(p) >= 4 else None


def _rel(stats: dict, prefix: str, a: str, b: str, c: str) -> None:
    """Count how a field `a` relates to the buyer phone `b` and recipient phone `c`."""
    stats[f"{prefix}_present"] += bool(a)
    if a:
        stats[f"{prefix}_is_buyer"] += a == b
        stats[f"{prefix}_is_recipient"] += a == c
        stats[f"{prefix}_is_neither"] += a != b and a != c


async def phone_audit(days: int = 35, max_pages: int = 10, limit: int = 30,
                      today: date | None = None, month: str | None = None) -> dict[str, Any]:
    """Evidence for the phone fallback, with no personal data in the output.

    month="YYYY-MM": every order created that month (any occasion). Otherwise the orders behind the
    reminders due in the next `days`. Phones are only compared with each other (booleans/counts);
    the sample shows last 4 digits. The key test is on orders where the customer profile phone
    (the buyer, by definition) and the shipping phone (the recipient) both exist and differ:
    does the order/billing phone match the buyer, the recipient, or neither?
    """
    today = today or local_today()
    if month:
        import calendar
        y, m = int(month[:4]), int(month[5:7])
        q = (f"created_at:>={y:04d}-{m:02d}-01 "
             f"created_at:<={y:04d}-{m:02d}-{calendar.monthrange(y, m)[1]:02d}")
        occasion_only = False
    else:
        last_send = today + timedelta(days=days)
        d_start = occasions.add_years(today + timedelta(days=occasions.SEND_DAYS_BEFORE), -1)
        d_end = occasions.add_years(last_send + timedelta(days=occasions.SEND_DAYS_BEFORE), -1)
        q = _search_query(d_start - timedelta(days=CREATED_LOOKBACK_DAYS), d_end + timedelta(days=1), False)
        occasion_only = True
    orders, truncated = await _fetch(q, max_pages)

    st: dict[str, int] = {k: 0 for k in (
        "orders", "customer_phone", "order_phone", "billing_phone", "shipping_phone",
        "buyer_name_equals_recipient_name",
        "buyer_and_recipient_phones_differ",
        "order_present", "order_is_buyer", "order_is_recipient", "order_is_neither",
        "billing_present", "billing_is_buyer", "billing_is_recipient", "billing_is_neither",
        "no_customer_phone",
        "nocust_order_present", "nocust_order_is_recipient", "nocust_billing_present",
        "nocust_billing_is_recipient", "nocust_order_equals_billing",
        "nocust_no_fallback_phone_at_all",
        "nocust_billing_differs_from_shipping", "nocust_billing_name_matches_buyer",
        "nocust_billing_differs_and_name_matches")}
    sample: list[dict] = []
    cats: dict[str, list[str]] = {k: [] for k in (
        "order_phone_is_recipient", "order_phone_is_neither", "billing_phone_is_recipient",
        "no_customer_phone_order_phone_is_recipient", "no_customer_phone_order_phone_present",
        "no_customer_phone_and_nothing_to_fall_back_on")}

    def note(cat: str, name: str) -> None:
        if len(cats[cat]) < limit:
            cats[cat].append(name)

    for o in orders:
        if occasion_only:
            occ, _ = occasions.classify_tags(o["tags"])
            attrs0 = {a["key"]: a["value"] for a in o.get("customAttributes") or []}
            dd0, _s = occasions.delivery_date(attrs0, o["tags"], o["createdAt"])
            if occ is None or dd0 is None or not (today <= occasions.send_date(dd0) <= today + timedelta(days=days)):
                continue
        c = o.get("customer") or {}
        ship_addr = o.get("shippingAddress") or {}
        raw = {"customer": c.get("phone"), "order": o.get("phone"),
               "billing": (o.get("billingAddress") or {}).get("phone"), "shipping": ship_addr.get("phone")}
        n = {k: (optin.normalize_phone(v) if v else "") for k, v in raw.items()}
        n = {k: (v if len(v) >= 11 else "") for k, v in n.items()}
        st["orders"] += 1
        for k in ("customer", "order", "billing", "shipping"):
            st[f"{k}_phone"] += bool(n[k])
        bn, rn = occasions.normalize(c.get("firstName") or ""), occasions.normalize(ship_addr.get("firstName") or "")
        st["buyer_name_equals_recipient_name"] += bool(bn and bn == rn)
        if n["customer"] and n["shipping"] and n["customer"] != n["shipping"]:
            st["buyer_and_recipient_phones_differ"] += 1
            _rel(st, "order", n["order"], n["customer"], n["shipping"])
            _rel(st, "billing", n["billing"], n["customer"], n["shipping"])
            if n["order"] and n["order"] == n["shipping"]:
                note("order_phone_is_recipient", o["name"])
            elif n["order"] and n["order"] != n["customer"]:
                note("order_phone_is_neither", o["name"])
            if n["billing"] and n["billing"] == n["shipping"]:
                note("billing_phone_is_recipient", o["name"])
        if not n["customer"]:
            st["no_customer_phone"] += 1
            st["nocust_order_present"] += bool(n["order"])
            st["nocust_order_is_recipient"] += bool(n["order"] and n["order"] == n["shipping"])
            st["nocust_billing_present"] += bool(n["billing"])
            st["nocust_billing_is_recipient"] += bool(n["billing"] and n["billing"] == n["shipping"])
            st["nocust_order_equals_billing"] += bool(n["order"] and n["order"] == n["billing"])
            st["nocust_no_fallback_phone_at_all"] += not (n["order"] or n["billing"])
            if n["billing"]:
                differs = n["billing"] != n["shipping"]
                st["nocust_billing_differs_from_shipping"] += differs
                st["nocust_billing_name_matches_buyer"] += billing_is_buyers(o)
                st["nocust_billing_differs_and_name_matches"] += differs and billing_is_buyers(o)
            if n["order"] and n["order"] == n["shipping"]:
                note("no_customer_phone_order_phone_is_recipient", o["name"])
            elif n["order"]:
                note("no_customer_phone_order_phone_present", o["name"])
            if not (n["order"] or n["billing"]):
                note("no_customer_phone_and_nothing_to_fall_back_on", o["name"])
        if len(sample) < limit:
            chosen, source = pick_phone(o, fallback=True)
            sample.append({"order": o["name"], "phones_last4": {k: _l4(v) for k, v in raw.items()},
                           "fallback_would_pick": {"source": source, "last4": chosen[-4:]} if chosen
                           else {"source": None, "reason": source}})
    return {"scope": month or f"next {days} days of reminders", "truncated": truncated,
            "orders_scanned": len(orders), "stats": st,
            "orders": cats, "sample": sample}
