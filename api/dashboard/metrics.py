"""The dashboard numbers. Pure functions over rows already loaded, so they can be tested alone."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta

from ..attendance.hours import local_day, parse

ATTRIBUTION_DAYS = 7
NO_LABEL = "Sin etiqueta"
STAGES = [("nuevo", "preparando"), ("preparando", "listo"), ("listo", "en_camino"), ("en_camino", "entregado")]


def matches(o: dict, occasion: str = "", zone: str = "", payment: str = "") -> bool:
    return ((not occasion or (o["occasion"] or NO_LABEL) == occasion) and (not zone or (o["zone"] or NO_LABEL) == zone)
            and (not payment or o["payment"] == payment))


def totals(orders: list[dict]) -> dict:
    live = [o for o in orders if not o["cancelled"]]
    paid = [o for o in live if o["payment"] == "paid"]
    revenue = round(sum(float(o["total"]) for o in paid), 2)
    return {"revenue": revenue, "orders": len(live), "average": round(revenue / len(paid), 2) if paid else 0,
            "pending": sum(o["payment"] == "pending" for o in live), "cancelled": len(orders) - len(live)}


def _top(counter: dict, limit: int = 8) -> list[dict]:
    return [{"label": k, "value": round(v, 2)} for k, v in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]


def sales(orders: list[dict], start: date, end: date) -> dict:
    live = [o for o in orders if not o["cancelled"]]
    by_day = {(start + timedelta(days=i)).isoformat(): 0.0 for i in range((end - start).days + 1)}
    orders_by_day: Counter = Counter()
    occasion: dict[str, float] = defaultdict(float)
    zones: Counter = Counter()
    products: Counter = Counter()
    for o in live:
        orders_by_day[o["day"]] += 1
        zones[o["zone"] or NO_LABEL] += 1
        for p in o["products"] or []:
            products[p["title"]] += p["quantity"]
        if o["payment"] == "paid":
            occasion[o["occasion"] or NO_LABEL] += float(o["total"])
            if o["day"] in by_day:
                by_day[o["day"]] += float(o["total"])
    return {"by_day": [{"day": d, "revenue": round(v, 2), "orders": orders_by_day[d]} for d, v in by_day.items()], "by_occasion": _top(occasion),
            "zones": _top(zones), "products": _top(products),
            "customers": {"new": sum(not o["is_returning"] for o in live), "returning": sum(o["is_returning"] for o in live)}}


def promo(messages: list[dict], statuses: list[dict], orders: list[dict]) -> dict:
    """A purchase counts for a message when the same customer (or phone) ordered within 7 days after it.
    Each order counts once, for the latest message before it. Some would have bought anyway."""
    seen: dict[str, set[str]] = defaultdict(set)
    for s in statuses:
        seen[s["wamid"]].add(s["status"])
    messages = sorted(messages, key=lambda m: parse(m["sent_at"]))
    bought: dict[str, dict] = {}
    for o in orders:
        if o["cancelled"] or o["payment"] != "paid":
            continue
        made = parse(o["created_at"])
        hits = [m for m in messages
                if timedelta(0) <= made - parse(m["sent_at"]) <= timedelta(days=ATTRIBUTION_DAYS)
                and ((m["customer_id"] and m["customer_id"] == o["customer_id"])
                     or (m["phone_hash"] and m["phone_hash"] == o["phone_hash"]))]
        if hits:
            bought[o["id"]] = {"wamid": hits[-1]["wamid"], "total": float(o["total"])}
    buyers = Counter(b["wamid"] for b in bought.values())
    money: dict[str, float] = defaultdict(float)
    for b in bought.values():
        money[b["wamid"]] += b["total"]

    def summary(rows: list[dict]) -> dict:
        return {"sent": len(rows),
                "delivered": sum(bool(seen[m["wamid"]] & {"delivered", "read"}) for m in rows),
                "read": sum("read" in seen[m["wamid"]] for m in rows),
                "failed": sum("failed" in seen[m["wamid"]] for m in rows),
                "orders": sum(buyers[m["wamid"]] for m in rows),
                "revenue": round(sum(money[m["wamid"]] for m in rows), 2)}

    templates: dict[str, list[dict]] = defaultdict(list)
    for m in messages:
        templates[m["template"]].append(m)
    return {**summary(messages), "templates": [{"template": k, **summary(v)} for k, v in sorted(templates.items())]}


def operation(orders: list[tuple[date, dict]], start: date, end: date, today: date) -> dict:
    """`orders` are (delivery date, board order) pairs covering [start, max(end, today + 7)]."""
    on_time = delivered = 0
    minutes: dict[tuple[str, str], list[float]] = defaultdict(list)
    no_route = upcoming = pending = 0
    for due, o in orders:
        status = o["board"]["status"]
        if status == "cancelado":
            continue
        first: dict[str, str] = {}
        for h in o["board"]["history"]:
            first.setdefault(h["status"], h["at"])
        if start <= due <= end:
            if "entregado" in first:
                delivered += 1
                on_time += local_day(first["entregado"]) <= due
            first.setdefault("nuevo", o["created_at"])
            for a, b in STAGES:
                if a in first and b in first:
                    gap = (parse(first[b]) - parse(first[a])).total_seconds() / 60
                    if gap >= 0:
                        minutes[(a, b)].append(gap)
        if status != "entregado":
            if due == today and not any(t.strip().lower().startswith("ruta:") for t in o["tags"]):
                no_route += 1
            if today <= due < today + timedelta(days=7):
                upcoming += 1
            if due >= today and o["financial_status"] == "pending":
                pending += 1
    return {"delivered": delivered, "on_time": on_time,
            "stages": [{"from": a, "to": b, "minutes": round(sum(v) / len(v)) if (v := minutes[(a, b)]) else None}
                       for a, b in STAGES],
            "today_without_route": no_route, "next_7_days": upcoming, "pending_payment": pending}
