"""San Valentín mode: the switch, unit counting and the change feed."""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import orders as o

app = FastAPI()
app.include_router(o.router)
client = TestClient(app)


class FakeRedis:
    def __init__(self):
        self.kv: dict = {}
        self.z: dict[str, dict] = {}

    async def get(self, k):
        return self.kv.get(k)

    async def set(self, k, v, ex=None, nx=False):
        if nx and k in self.kv:
            return None
        self.kv[k] = v
        return True

    async def delete(self, k):
        self.kv.pop(k, None)

    async def mget(self, *ks):
        return [self.kv.get(k) for k in ks]

    async def zadd(self, k, m):
        self.z.setdefault(k, {}).update(m)

    async def zrangebyscore(self, k, lo, hi):
        return [g for g, score in self.z.get(k, {}).items() if score >= float(lo)]


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(o, "_get_redis", lambda: fake)
    monkeypatch.delenv("AUTH_REQUIRED", raising=False)
    monkeypatch.setattr(o, "ORDERS_API_KEY", "")
    return fake


def _put(redis, gid="gid://shopify/Order/1", quantities=(1,), status="nuevo"):
    order = {
        "id": gid, "name": "#1", "created_at": "2027-02-10T10:00:00+00:00",
        "financial_status": "paid", "total_price": 1.0, "currency": "MXN", "tags": [],
        "customer": {"first_name": "", "last_name": "", "email": "", "phone": ""},
        "shipping_address": {"name": "", "address1": "", "city": "", "province": "", "phone": ""},
        "line_items": [{"id": f"li{i}", "title": "Ramo", "quantity": q, "price": 1.0}
                       for i, q in enumerate(quantities)],
        "note_attributes": [],
        "board": {"status": status, "dismissed": False, "internal_notes": "",
                  "updated_at": "2027-02-10T10:00:00+00:00", "history": []},
    }
    redis.kv[o._order_key(gid)] = json.dumps(order)
    return gid


def _tap(gid, delta=1, li="li0", extra=()):
    refs = [{"order_id": gid, "line_item_id": li}, *extra]
    return client.post("/board/production", json={"delta": delta, "candidates": refs}).json()


def test_switch_is_off_until_turned_on(redis):
    assert client.get("/board/settings").json()["valentine_mode"] is False
    assert client.put("/board/settings", json={"valentine_mode": True}).status_code == 200
    assert client.get("/board/settings").json()["valentine_mode"] is True


def test_units_move_the_order_to_listo_and_back(redis):
    gid = _put(redis, quantities=(2,))
    board = _tap(gid)["order"]["board"]
    assert (board["status"], board["items"]["li0"]["made"]) == ("preparando", 1)
    assert _tap(gid)["order"]["board"]["status"] == "listo"
    assert _tap(gid)["order"] is None                       # nothing left to make
    board = _tap(gid, -1)["order"]["board"]
    assert (board["status"], board["items"]["li0"]["made"]) == ("preparando", 1)


def test_order_waits_for_its_slowest_product(redis):
    gid = _put(redis, quantities=(1, 1))
    assert _tap(gid)["order"]["board"]["status"] == "nuevo"
    assert _tap(gid, li="li1")["order"]["board"]["status"] == "listo"


def test_a_full_candidate_falls_through_to_the_next(redis):
    full = _put(redis, "gid://shopify/Order/1", status="listo")
    free = _put(redis, "gid://shopify/Order/2")
    out = _tap(full, extra=[{"order_id": free, "line_item_id": "li0"}])
    assert out["order"]["id"] == free
    assert [x["id"] for x in out["stale"]] == [full]


def test_units_on_the_road_cannot_be_taken_back(redis):
    gid = _put(redis, status="en_camino")
    assert _tap(gid, -1)["order"] is None


def test_patch_keeps_the_count_unless_the_status_changes(redis):
    gid = _put(redis, quantities=(3,))
    _tap(gid)
    body = client.patch(f"/orders/{gid}", json={"board": {"card_printed_at": "2027-02-10T11:00:00Z"}}).json()
    assert body["board"]["items"]["li0"]["made"] == 1
    body = client.patch(f"/orders/{gid}", json={"board": {"status": "listo"}}).json()
    assert body["board"]["items"]["li0"]["made"] is None


def test_change_feed_returns_what_was_saved(redis):
    gid = _put(redis)
    since = client.get("/board/settings").json()["now"]
    assert client.get("/board/changes", params={"since": since + 100}).json()["orders"] == []
    _tap(gid)
    out = client.get("/board/changes", params={"since": since}).json()
    assert [x["id"] for x in out["orders"]] == [gid]


def test_routes_need_a_role_when_login_is_on(redis, monkeypatch, fake_supabase):
    monkeypatch.setenv("AUTH_REQUIRED", "on")
    florist = fake_supabase.add_user("florista")
    assert client.get("/board/settings").status_code == 401
    assert client.put("/board/settings", json={"valentine_mode": True}, headers=florist).status_code == 403


def test_a_held_lock_refuses_the_write(redis, monkeypatch):
    async def no_wait(_):
        return None

    gid = _put(redis)
    redis.kv[f"{o._LOCK_PREFIX}{gid}"] = "1"
    monkeypatch.setattr(o.asyncio, "sleep", no_wait)
    res = client.post("/board/production", json={"delta": 1, "candidates": [{"order_id": gid, "line_item_id": "li0"}]})
    assert res.status_code == 503
