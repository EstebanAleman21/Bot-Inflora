"""AUTH_REQUIRED: who can reach the protected routes, and that changes are attributed."""
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from api.webhook import app
from tests.test_orders import _make_order

client = TestClient(app)

PROTECTED = [("GET", "/orders"), ("POST", "/orders/backfill"), ("PATCH", "/orders/x"),
             ("GET", "/api/promo/optins"), ("POST", "/api/promo/send/run"),
             ("GET", "/api/debug/order"), ("GET", "/api/debug/shipping"), ("GET", "/api/debug/delivery")]


@pytest.fixture
def enforced(monkeypatch, fake_supabase):
    monkeypatch.setenv("AUTH_REQUIRED", "on")
    monkeypatch.delenv("PROMO_API_KEY", raising=False)
    monkeypatch.delenv("ORDERS_API_KEY", raising=False)
    return fake_supabase


@pytest.mark.parametrize("method,path", PROTECTED)
def test_login_required(enforced, method, path):
    assert client.request(method, path, json={}).status_code == 401


@pytest.mark.parametrize("role", ["florista", "conductor"])
@pytest.mark.parametrize("method,path", PROTECTED)
def test_floor_staff_are_refused(enforced, role, method, path):
    assert client.request(method, path, json={}, headers=enforced.add_user(role)).status_code == 403


@pytest.mark.parametrize("role", ["admin", "manager"])
def test_board_roles_can_read_orders(enforced, role):
    with patch("api.orders._sync_recent", new=AsyncMock()), patch("api.orders._list_orders", new=AsyncMock(return_value=[])):
        assert client.get("/orders", headers=enforced.add_user(role)).status_code == 200


def test_manager_is_not_a_promo_or_debug_admin(enforced):
    headers = enforced.add_user("manager")
    assert client.get("/api/promo/optins", headers=headers).status_code == 403
    assert client.get("/api/debug/shipping", headers=headers).status_code == 403
    assert client.get("/api/debug/shipping", headers=enforced.add_user("admin")).status_code == 400  # in: missing ?zip


def test_api_key_still_works_for_scripts(enforced, monkeypatch):
    monkeypatch.setenv("PROMO_API_KEY", "k")
    with patch("api.orders.ORDERS_API_KEY", "o"), patch("api.orders._backfill_orders", new=AsyncMock(return_value=0)):
        assert client.post("/orders/backfill", headers={"X-API-Key": "o"}).status_code == 200
        assert client.post("/orders/backfill", headers={"X-API-Key": "bad"}).status_code == 401
    with patch("api.promo.admin.sender.status", new=AsyncMock(return_value={})):
        assert client.get("/api/promo/send/status", headers={"X-API-Key": "k"}).status_code == 200


def _patch_order(headers, order):
    with patch("api.orders._load_order", new=AsyncMock(return_value=order)), \
         patch("api.orders._save_order", new=AsyncMock()), \
         patch("api.orders._load_overrides", new=AsyncMock(return_value={})):
        return client.patch("/orders/x", json={"board": {"status": "preparando"}}, headers=headers)


@pytest.mark.parametrize("switch", ["on", "off"])
def test_changes_record_who_made_them(monkeypatch, fake_supabase, switch):
    monkeypatch.setenv("AUTH_REQUIRED", switch)
    board = _patch_order(fake_supabase.add_user("manager", username="ana"), _make_order()).json()["board"]
    assert board["updated_by"] == "ana"
    assert board["history"][-1]["by"] == "ana"


def test_switch_off_keeps_the_board_open_even_with_a_bad_session(monkeypatch, fake_supabase):
    monkeypatch.delenv("AUTH_REQUIRED", raising=False)
    with patch("api.orders.ORDERS_API_KEY", ""):
        resp = _patch_order({"Authorization": "Bearer expired"}, _make_order())
    assert resp.status_code == 200
    assert resp.json()["board"]["updated_by"] is None
