"""Dashboard: access, the Shopify/promo copy and the numbers. Shopify, Redis and Supabase are faked."""
from __future__ import annotations

import asyncio
import json
from datetime import date, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from api.common import supabase
from api.dashboard import metrics, router, store, sync
from api.promo import delivery, schedule, sender
from api.webhook import app

from .conftest import FakeSupabase

client = TestClient(app)
KEYS = {"order_facts": ("id",), "promo_messages": ("wamid",), "promo_statuses": ("wamid", "status"), "dashboard_state": ("key",)}


class Fake(FakeSupabase):
    def __init__(self):
        super().__init__()
        self.tables: dict[str, dict] = {}

    def handle(self, request: httpx.Request) -> httpx.Response:
        table = request.url.path.removeprefix("/rest/v1/")
        if table not in KEYS:
            return super().handle(request)
        rows = self.tables.setdefault(table, {})
        if request.method == "POST":
            for row in json.loads(request.content):
                rows[tuple(row[k] for k in KEYS[table])] = row
            return httpx.Response(201)
        out = list(rows.values())
        for column, value in request.url.params.multi_items():
            op, _, want = value.partition(".")
            if op == "gte":
                out = [r for r in out if r[column] >= want]
            elif op == "lte":
                out = [r for r in out if r[column] <= want]
        return httpx.Response(200, json=out)


class FakeRedis:
    def __init__(self):
        self.data: dict = {}

    async def get(self, key):
        return self.data.get(key)

    async def lrange(self, key, a, b):
        return self.data.get(key, [])


@pytest.fixture
def db(monkeypatch, fake_supabase):
    fake = Fake()
    monkeypatch.setattr(supabase, "_transport", httpx.MockTransport(fake.handle))
    return fake


def _node(n, **extra):
    return {"id": f"gid://shopify/Order/{n}", "name": f"#{n}", "createdAt": "2026-12-20T18:00:00Z", "updatedAt": "2026-12-20T19:00:00Z",
            "cancelledAt": None, "test": False, "tags": ["Ocasion: cumpleaños"], "displayFinancialStatus": "PAID",
            "currentTotalPriceSet": {"shopMoney": {"amount": "500.0"}}, "customer": {"id": "c1", "phone": "8112345678", "numberOfOrders": "3"},
            "shippingAddress": {"city": "san pedro garza garcía"}, "lineItems": {"nodes": [{"title": "Rosas", "quantity": 2}]}, **extra}


def _page(nodes, more=False):
    return {"data": {"orders": {"pageInfo": {"hasNextPage": more, "endCursor": "x"}, "nodes": nodes}}}


@pytest.mark.parametrize("role", ["manager", "florista", "conductor"])
def test_only_admins(db, role):
    who = db.add_user(role)
    assert client.get("/dashboard?from=2026-12-01&to=2026-12-28", headers=who).status_code == 403
    assert client.post("/dashboard/sync", headers=who).status_code == 403
    assert client.get("/dashboard/export.csv?from=2026-12-01&to=2026-12-28", headers=who).status_code == 403
    assert client.get("/dashboard?from=2026-12-01&to=2026-12-28").status_code == 401


def test_sync_copies_orders_and_resumes_from_the_last_one(db, monkeypatch):
    gql = AsyncMock(side_effect=[_page([_node(1), _node(2, test=True)], more=True), _page([_node(3, displayFinancialStatus="PENDING")])])
    monkeypatch.setattr(sync, "shopify_gql", gql)
    assert asyncio.run(sync.sync_orders(budget=-1)) == {"orders": 1, "complete": False}
    assert asyncio.run(sync.sync_orders()) == {"orders": 1, "complete": True}
    assert "2026-12-20T19:00:00Z" in gql.call_args.args[1]["q"]
    row = db.tables["order_facts"][("gid://shopify/Order/1",)]
    assert (row["payment"], row["occasion"], row["zone"], row["is_returning"]) == ("paid", "Cumpleanos", "San Pedro Garza Garcia", True)
    assert "8112345678" not in json.dumps(row)


def test_sync_copies_only_live_promo_sends(db, monkeypatch):
    redis = FakeRedis()
    today = schedule.local_today().isoformat()
    base = {"ts": "2026-12-20T16:00:00+00:00", "order": "#1", "occasion": "cumpleanos", "template": "t", "ok": True}
    redis.data[sender.LOG + today] = [json.dumps({**base, "mode": "live", "wamid": "w1"}), json.dumps({**base, "mode": "test", "wamid": "w2"})]
    redis.data[schedule.ENTRY + "1"] = json.dumps({"customer_id": "c1", "phone": "528112345678"})
    redis.data[delivery.STATUS_LOG + today] = [json.dumps({"id": "w1", "status": "read", "ts": "2026-12-20T17:00:00+00:00"})]
    monkeypatch.setattr(sync, "get_redis", lambda: redis)
    assert asyncio.run(sync.sync_promo()) == {"messages": 1, "statuses": 1}
    assert db.tables["promo_messages"][("w1",)]["phone_hash"] == sync.phone_hash("8112345678")


def test_dashboard_filters_compares_and_survives_a_broken_section(db, monkeypatch):
    boss = db.add_user("admin")
    for n, day, extra in [(1, "2026-12-20", {}), (2, "2026-12-20", {"tags": []}), (3, "2026-12-05", {})]:
        row = sync.order_row(_node(n, createdAt=f"{day}T18:00:00Z", **extra))
        asyncio.run(store.upsert("order_facts", [row], "id"))
    asyncio.run(store.set_state(history_from="2026-11-01"))
    for name in ("_audience", "_operation", "_team"):
        monkeypatch.setattr(router, name, AsyncMock(side_effect=RuntimeError("down")))
    body = client.get("/dashboard?from=2026-12-15&to=2026-12-28&occasion=Cumpleanos", headers=boss).json()
    assert body["totals"]["revenue"] == 500 and body["previous"]["revenue"] == 500
    day = next(d for d in body["by_day"] if d["day"] == "2026-12-20")
    assert (day["revenue"], day["orders"]) == (500, 1)
    assert body["options"]["occasions"] == ["Cumpleanos", "Sin etiqueta"]
    assert body["errors"] == ["audience", "operation", "team"] and body["promo"]["sent"] == 0
    # not enough history: no comparison rather than a misleading one
    asyncio.run(store.set_state(history_from="2026-12-10"))
    assert client.get("/dashboard?from=2026-12-15&to=2026-12-28", headers=boss).json()["previous"] is None
    csv = client.get("/dashboard/export.csv?from=2026-12-15&to=2026-12-28", headers=boss).text
    assert "#1" in csv and "#3" not in csv


def test_bad_range(db):
    assert client.get("/dashboard?from=2026-12-28&to=2026-12-01", headers=db.add_user("admin")).status_code == 422


def _order(oid, day, total=100, **extra):
    return {"id": oid, "created_at": f"{day}T18:00:00+00:00", "total": total, "payment": "paid", "cancelled": False,
            "customer_id": "c1", "phone_hash": None, **extra}


def test_promo_counts_each_order_once_within_seven_days():
    msg = lambda w, day: {"wamid": w, "template": "t", "sent_at": f"{day}T16:00:00+00:00", "customer_id": "c1", "phone_hash": None}
    result = metrics.promo([msg("a", "2026-12-01"), msg("b", "2026-12-03")],
                           [{"wamid": "a", "status": "read"}, {"wamid": "b", "status": "failed"}],
                           [_order("in", "2026-12-04"), _order("late", "2026-12-20"), _order("before", "2026-11-30")])
    assert (result["sent"], result["delivered"], result["read"], result["failed"], result["orders"], result["revenue"]) == (2, 1, 1, 1, 1, 100)


def test_operation():
    today = date(2026, 12, 28)
    order = lambda status, history, tags=(): {"created_at": "2026-12-27T15:00:00Z", "tags": list(tags), "financial_status": "pending",
                                              "board": {"status": status, "history": [{"status": s, "at": at} for s, at in history]}}
    result = metrics.operation([
        (today, order("entregado", [("preparando", "2026-12-27T17:00:00Z"), ("entregado", "2026-12-28T18:00:00Z")])),
        (today - timedelta(days=1), order("entregado", [("entregado", "2026-12-28T18:00:00Z")])),
        (today, order("nuevo", [])),
        (today, order("cancelado", [])),
    ], today - timedelta(days=13), today, today)
    assert (result["delivered"], result["on_time"], result["today_without_route"], result["next_7_days"], result["pending_payment"]) == (2, 1, 1, 1, 1)
    assert result["stages"][0]["minutes"] == 120
