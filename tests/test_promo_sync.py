"""Tests for Shopify consent sync and the promo admin API (all I/O mocked)."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.promo import admin, optin, shopify_sync
from tests.test_promo_optin import FakeRedis


def _cust(phone, state, ts="2026-01-10T00:00:00Z", addr_phone=None):
    return {"id": "gid://shopify/Customer/1", "phone": phone,
            "defaultAddress": {"phone": addr_phone} if addr_phone else None,
            "smsMarketingConsent": {"marketingState": state, "marketingOptInLevel": "SINGLE_OPT_IN",
                                    "consentUpdatedAt": ts} if state else None}


def _page(nodes, has_next=False, cursor=None):
    return {"data": {"customers": {"pageInfo": {"hasNextPage": has_next, "endCursor": cursor}, "nodes": nodes}}}


@pytest.fixture
def redis():
    r = FakeRedis()
    with patch("api.promo.optin.get_redis", return_value=r), patch("api.promo.admin.get_redis", return_value=r), \
         patch("api.promo.writeback.get_redis", return_value=r), \
         patch("api.promo.writeback.unsubscribe_in_shopify", AsyncMock(return_value={"customers": 0, "updated": 0})):
        yield r


class TestSync:
    @pytest.mark.asyncio
    async def test_imports_subscribed_and_unsubscribed_only(self, redis):
        nodes = [_cust("+528111111111", "SUBSCRIBED"), _cust("+528122222222", "UNSUBSCRIBED"),
                 _cust("+528133333333", "NOT_SUBSCRIBED"), _cust("+528144444444", "PENDING"),
                 _cust("+528155555555", None), _cust(None, "SUBSCRIBED"), _cust("12345", "SUBSCRIBED")]
        with patch.object(shopify_sync, "shopify_gql", AsyncMock(return_value=_page(nodes))):
            st = await shopify_sync.sync_consent(dry_run=False)
        assert (st["opted_in"], st["opted_out"], st["skipped_no_consent"], st["skipped_no_phone"]) == (1, 1, 3, 2)
        assert await optin.is_sendable("528111111111")
        assert await optin.get_status("528122222222") == "opted_out"
        assert await optin.get_status("528133333333") is None
        assert (await optin.get_record("528111111111"))["source"] == "shopify_sms"

    @pytest.mark.asyncio
    async def test_dry_run_writes_nothing(self, redis):
        with patch.object(shopify_sync, "shopify_gql", AsyncMock(return_value=_page([_cust("+528111111111", "SUBSCRIBED")]))):
            st = await shopify_sync.sync_consent(dry_run=True)
        assert st["opted_in"] == 1 and redis.kv == {}

    @pytest.mark.asyncio
    async def test_falls_back_to_address_phone(self, redis):
        with patch.object(shopify_sync, "shopify_gql", AsyncMock(return_value=_page([_cust(None, "SUBSCRIBED", addr_phone="8111111111")]))):
            await shopify_sync.sync_consent(dry_run=False)
        assert await optin.is_sendable("528111111111")

    @pytest.mark.asyncio
    async def test_local_optout_survives_older_shopify_subscription(self, redis):
        await optin.record_optout("528111111111", "whatsapp_keyword")  # now (2026+) > consentUpdatedAt
        with patch.object(shopify_sync, "shopify_gql", AsyncMock(return_value=_page([_cust("+528111111111", "SUBSCRIBED", ts="2020-01-01T00:00:00Z")]))):
            st = await shopify_sync.sync_consent(dry_run=False)
        assert st["kept_local_optout"] == 1
        assert not await optin.is_sendable("528111111111")

    @pytest.mark.asyncio
    async def test_newer_shopify_resubscribe_wins(self, redis):
        await optin.record_optout("528111111111", "whatsapp_keyword")
        with patch.object(shopify_sync, "shopify_gql", AsyncMock(return_value=_page([_cust("+528111111111", "SUBSCRIBED", ts="2099-01-01T00:00:00Z")]))):
            await shopify_sync.sync_consent(dry_run=False)
        assert await optin.is_sendable("528111111111")

    @pytest.mark.asyncio
    async def test_pagination_and_truncation(self, redis):
        pages = [_page([_cust("+528111111111", "SUBSCRIBED")], True, "c1"), _page([_cust("+528122222222", "SUBSCRIBED")], True, "c2")]
        with patch.object(shopify_sync, "shopify_gql", AsyncMock(side_effect=pages)):
            st = await shopify_sync.sync_consent(max_pages=2, dry_run=True)
        assert st["customers"] == 2 and st["truncated"] is True

    @pytest.mark.asyncio
    async def test_graphql_errors_raise(self, redis):
        with patch.object(shopify_sync, "shopify_gql", AsyncMock(return_value={"errors": [{"message": "Field 'x' doesn't exist"}]})):
            with pytest.raises(RuntimeError):
                await shopify_sync.sync_consent()


app = FastAPI()
app.include_router(admin.router)
client = TestClient(app)


class TestAdminApi:
    def test_post_and_list(self, redis):
        r = client.post("/api/promo/optins", json={"phones": ["8111111111", "bad", "+52 81 2222 2222"], "source": "in_store"})
        assert r.json() == {"recorded": 2, "invalid": ["bad"]}
        client.post("/api/promo/optins", json={"phones": ["528111111111"], "status": "opted_out", "source": "manual"})
        out = client.get("/api/promo/optins").json()
        assert (out["total"], out["opted_in"], out["opted_out"]) == (2, 1, 1)

    def test_sync_endpoint_defaults_to_dry_run(self, redis):
        with patch.object(shopify_sync, "shopify_gql", AsyncMock(return_value=_page([_cust("+528111111111", "SUBSCRIBED")]))):
            out = client.post("/api/promo/optins/sync-shopify").json()
        assert out["dry_run"] is True and out["opted_in"] == 1 and redis.kv == {}

    def test_sync_shopify_error_is_502(self, redis):
        with patch.object(shopify_sync, "shopify_gql", AsyncMock(return_value={"errors": [{"message": "boom"}]})):
            assert client.post("/api/promo/optins/sync-shopify").status_code == 502

    def test_api_key_enforced_when_set(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_API_KEY", "k")
        assert client.get("/api/promo/optins").status_code == 401
        assert client.get("/api/promo/optins", headers={"X-API-Key": "k"}).status_code == 200
