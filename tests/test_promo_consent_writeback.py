"""Tests for the live consent check and the Shopify opt-out write-back (all I/O mocked)."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.promo import admin, consent, optin, writeback
from tests.test_promo_optin import FakeRedis


def _shop(state, ts="2026-01-10T00:00:00Z"):
    return {"marketingState": state, "marketingOptInLevel": "SINGLE_OPT_IN", "consentUpdatedAt": ts}


def _local(status, at, source="whatsapp_keyword"):
    return {"status": status, "at": at, "source": source}


@pytest.fixture
def redis():
    r = FakeRedis()
    with patch("api.promo.optin.get_redis", return_value=r), patch("api.promo.writeback.get_redis", return_value=r):
        yield r


class TestDecide:
    def test_no_events_means_not_sendable_in_opt_in_mode(self):
        assert consent.decide(None, None, mode="opt_in") == (False, "no_consent")
        assert consent.decide(_shop("NOT_SUBSCRIBED"), None, mode="opt_in") == (False, "no_consent")
        assert consent.decide(_shop("PENDING"), None, mode="opt_in") == (False, "no_consent")

    def test_no_events_is_sendable_in_opt_out_mode(self):
        for shop in (None, _shop("NOT_SUBSCRIBED"), _shop("PENDING"), _shop(None)):
            assert consent.decide(shop, None, mode="opt_out") == (True, "no_objection")

    def test_opt_out_mode_is_the_default(self, monkeypatch):
        monkeypatch.delenv("PROMO_CONSENT_MODE", raising=False)
        assert consent.decide(None, None) == (True, "no_objection")
        monkeypatch.setenv("PROMO_CONSENT_MODE", "opt_in")
        assert consent.decide(None, None) == (False, "no_consent")
        monkeypatch.setenv("PROMO_CONSENT_MODE", "garbage")
        assert consent.decide(None, None)[0] is True

    def test_explicit_optouts_block_in_both_modes(self):
        for mode in ("opt_in", "opt_out"):
            assert consent.decide(_shop("UNSUBSCRIBED"), None, mode=mode) == (False, "opted_out_via_shopify")
            assert consent.decide(None, _local("opted_out", "2026-06-01T00:00:00+00:00"), mode=mode) == (False, "opted_out_via_local")

    def test_alta_after_baja_makes_sendable_again(self):
        assert consent.decide(None, _local("opted_in", "2026-07-01T00:00:00+00:00"), mode="opt_out")[0] is True

    def test_shopify_subscribed(self):
        assert consent.decide(_shop("SUBSCRIBED"), None) == (True, "opted_in_via_shopify")

    def test_shopify_unsubscribed(self):
        assert consent.decide(_shop("UNSUBSCRIBED"), None) == (False, "opted_out_via_shopify")

    def test_newer_local_optout_beats_older_shopify_subscription(self):
        assert consent.decide(_shop("SUBSCRIBED", "2026-01-01T00:00:00Z"), _local("opted_out", "2026-06-01T00:00:00+00:00")) == (False, "opted_out_via_local")

    def test_newer_shopify_resubscribe_beats_older_local_optout(self):
        assert consent.decide(_shop("SUBSCRIBED", "2026-09-01T00:00:00Z"), _local("opted_out", "2026-06-01T00:00:00+00:00")) == (True, "opted_in_via_shopify")

    def test_tie_goes_to_optout(self):
        assert consent.decide(_shop("SUBSCRIBED", "2026-06-01T00:00:00+00:00"), _local("opted_out", "2026-06-01T00:00:00+00:00"))[0] is False

    def test_local_only_instore_optin_without_shopify(self):
        assert consent.decide(None, _local("opted_in", "2026-06-01T00:00:00+00:00", "in_store")) == (True, "opted_in_via_local")

    def test_shopify_mirror_records_are_ignored(self):
        # a stale mirror must not override live Shopify state
        assert consent.decide(_shop("UNSUBSCRIBED", "2026-02-01T00:00:00Z"), _local("opted_in", "2026-06-01T00:00:00+00:00", "shopify_sms")) == (False, "opted_out_via_shopify")


def _order_resp(customer):
    return {"data": {"orders": {"nodes": [{"id": "gid://shopify/Order/1", "name": "#21", "phone": None, "customer": customer}]}}}


_CUSTOMER = {"id": "gid://shopify/Customer/9", "firstName": "Esteban", "phone": "+528111111111",
             "defaultAddress": None, "smsMarketingConsent": _shop("SUBSCRIBED")}


class TestCheck:
    @pytest.mark.asyncio
    async def test_unsubscribed_customer_blocked_even_in_opt_out_mode(self, redis):
        c = {**_CUSTOMER, "smsMarketingConsent": _shop("UNSUBSCRIBED")}
        with patch.object(consent, "shopify_gql", AsyncMock(return_value=_order_resp(c))):
            out = await consent.check(order="21")
        assert out["sendable"] is False and out["reason"] == "opted_out_via_shopify"

    @pytest.mark.asyncio
    async def test_not_subscribed_customer_with_phone_is_sendable_by_default(self, redis):
        c = {**_CUSTOMER, "smsMarketingConsent": _shop("NOT_SUBSCRIBED")}
        with patch.object(consent, "shopify_gql", AsyncMock(return_value=_order_resp(c))):
            out = await consent.check(order="21")
        assert out["sendable"] is True and out["reason"] == "no_objection"

    @pytest.mark.asyncio
    async def test_order_subscribed_is_sendable(self, redis):
        with patch.object(consent, "shopify_gql", AsyncMock(return_value=_order_resp(_CUSTOMER))):
            out = await consent.check(order="21")
        assert out["sendable"] is True and out["phone"] == "528111111111" and out["first_name"] == "Esteban"

    @pytest.mark.asyncio
    async def test_whatsapp_baja_after_subscription_blocks(self, redis):
        await optin.record_optout("528111111111", "whatsapp_keyword")   # now > 2026-01-10
        with patch.object(consent, "shopify_gql", AsyncMock(return_value=_order_resp(_CUSTOMER))):
            out = await consent.check(order="#21")
        assert out["sendable"] is False and out["reason"] == "opted_out_via_local"

    @pytest.mark.asyncio
    async def test_order_not_found(self, redis):
        with patch.object(consent, "shopify_gql", AsyncMock(return_value={"data": {"orders": {"nodes": []}}})):
            assert (await consent.check(order="999"))["reason"] == "order_not_found"

    @pytest.mark.asyncio
    async def test_customer_without_phone(self, redis):
        c = {**_CUSTOMER, "phone": None}
        with patch.object(consent, "shopify_gql", AsyncMock(return_value=_order_resp(c))):
            assert (await consent.check(order="21"))["reason"] == "no_phone"

    @pytest.mark.asyncio
    async def test_guest_order_without_customer(self, redis):
        with patch.object(consent, "shopify_gql", AsyncMock(return_value=_order_resp(None))):
            assert (await consent.check(order="21"))["sendable"] is False

    @pytest.mark.asyncio
    async def test_requires_an_identifier(self, redis):
        with pytest.raises(ValueError):
            await consent.check()


class TestWriteback:
    def test_phone_variants(self):
        assert writeback.phone_variants("5218111111111") == ["+528111111111", "+5218111111111"]
        assert writeback.phone_variants("12125551234") == ["+12125551234"]

    @pytest.mark.asyncio
    async def test_unsubscribes_every_matching_customer_once(self, redis):
        calls = []

        async def fake_gql(q, v=None):
            calls.append((q, v))
            if "PromoFindCustomers" in q:
                return {"data": {"customers": {"nodes": [{"id": "gid://shopify/Customer/9"}]}}}  # both variants return same id
            return {"data": {"customerSmsMarketingConsentUpdate": {"userErrors": []}}}

        with patch.object(writeback, "shopify_gql", fake_gql):
            res = await writeback.unsubscribe_in_shopify("528111111111")
        assert res == {"customers": 1, "updated": 1}
        mut = [v for q, v in calls if "PromoSmsUnsubscribe" in q]
        assert len(mut) == 1 and mut[0]["input"]["smsMarketingConsent"]["marketingState"] == "UNSUBSCRIBED"

    @pytest.mark.asyncio
    async def test_user_errors_raise(self, redis):
        async def fake_gql(q, v=None):
            if "PromoFindCustomers" in q:
                return {"data": {"customers": {"nodes": [{"id": "gid://shopify/Customer/9"}]}}}
            return {"data": {"customerSmsMarketingConsentUpdate": {"userErrors": [{"field": ["x"], "message": "no"}]}}}
        with patch.object(writeback, "shopify_gql", fake_gql), pytest.raises(RuntimeError):
            await writeback.unsubscribe_in_shopify("528111111111")

    @pytest.mark.asyncio
    async def test_optout_recorded_even_when_shopify_fails_and_is_queued(self, redis):
        with patch.object(writeback, "unsubscribe_in_shopify", AsyncMock(side_effect=RuntimeError("ACCESS_DENIED"))):
            res = await writeback.optout_with_writeback("5218111111111", "whatsapp_keyword")
        assert res["shopify"] == "queued" and "ACCESS_DENIED" in res["error"]
        assert await optin.get_status("528111111111") == "opted_out"
        assert json.loads(redis.kv[writeback.PENDING_KEY][0])["phone"] == "528111111111"

    @pytest.mark.asyncio
    async def test_retry_drains_queue_on_success(self, redis):
        redis.kv[writeback.PENDING_KEY] = [json.dumps({"phone": "528111111111", "at": "x"})]
        with patch.object(writeback, "unsubscribe_in_shopify", AsyncMock(return_value={})):
            out = await writeback.retry_pending()
        assert out == {"retried_ok": 1, "failed": 0, "remaining": 0}

    @pytest.mark.asyncio
    async def test_retry_requeues_on_failure(self, redis):
        redis.kv[writeback.PENDING_KEY] = [json.dumps({"phone": "528111111111", "at": "x"})]
        with patch.object(writeback, "unsubscribe_in_shopify", AsyncMock(side_effect=RuntimeError("x"))):
            out = await writeback.retry_pending()
        assert out == {"retried_ok": 0, "failed": 1, "remaining": 1}


app = FastAPI()
app.include_router(admin.router)
client = TestClient(app)


class TestEndpoints:
    def test_consent_endpoint(self, redis):
        with patch.object(consent, "shopify_gql", AsyncMock(return_value=_order_resp(_CUSTOMER))):
            out = client.get("/api/promo/consent", params={"order": "#21"}).json()
        assert out["sendable"] is True

    def test_consent_needs_identifier(self, redis):
        assert client.get("/api/promo/consent").status_code == 422

    def test_consent_shopify_error_is_502(self, redis):
        with patch.object(consent, "shopify_gql", AsyncMock(return_value={"errors": [{"message": "boom"}]})):
            assert client.get("/api/promo/consent", params={"order": "21"}).status_code == 502

    def test_admin_optout_writes_back(self, redis):
        wb = AsyncMock(return_value={"shopify": "ok"})
        with patch.object(admin.writeback, "optout_with_writeback", wb):
            client.post("/api/promo/optins", json={"phones": ["8111111111"], "status": "opted_out", "source": "manual"})
        wb.assert_awaited_once()

    def test_retry_endpoint(self, redis):
        assert client.post("/api/promo/optins/retry-writeback").json() == {"retried_ok": 0, "failed": 0, "remaining": 0}


def _node(i, state="SUBSCRIBED", phone="+528111111111", orders=1):
    return {"id": f"gid://shopify/Customer/{i}", "firstName": "Ana", "lastName": "Lopez", "phone": phone,
            "createdAt": "2026-01-01T00:00:00Z", "numberOfOrders": "3",
            "amountSpent": {"amount": "1500.0", "currencyCode": "MXN"}, "defaultAddress": None,
            "smsMarketingConsent": _shop(state) if state else None,
            "orders": {"nodes": [{"name": "#21", "tags": ["aniversario"]}] if orders else []}}


class TestListCustomers:
    @pytest.mark.asyncio
    async def test_shapes_rows_and_flags_sendable(self, redis):
        resp = {"data": {"customers": {"nodes": [_node(1), _node(2, None, "+528122222222", 0), _node(3, "SUBSCRIBED", None)]}}}
        with patch.object(consent, "shopify_gql", AsyncMock(return_value=resp)) as g:
            rows = await consent.list_customers(limit=3, sort="top")
        assert g.await_args.args[1] == {"first": 3, "sortKey": "TOTAL_SPENT"}
        assert rows[0]["sendable"] is True and rows[0]["last_order"] == "#21" and rows[0]["last_order_tags"] == ["aniversario"]
        assert rows[1]["sendable"] is True and rows[1]["reason"] == "no_objection" and rows[1]["last_order"] is None
        assert rows[2]["reason"] == "no_phone" and rows[2]["sendable"] is False

    def test_endpoint_refuses_without_api_key_configured(self, redis, monkeypatch):
        monkeypatch.delenv("PROMO_API_KEY", raising=False)
        monkeypatch.delenv("ORDERS_API_KEY", raising=False)
        assert client.get("/api/promo/customers").status_code == 503

    def test_endpoint_with_key(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_API_KEY", "k")
        resp = {"data": {"customers": {"nodes": [_node(1)]}}}
        with patch.object(consent, "shopify_gql", AsyncMock(return_value=resp)):
            assert client.get("/api/promo/customers").status_code == 401
            out = client.get("/api/promo/customers?sort=recent", headers={"X-API-Key": "k"}).json()
        assert out["count"] == 1 and out["customers"][0]["name"] == "Ana Lopez"

    def test_bad_sort_rejected(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_API_KEY", "k")
        assert client.get("/api/promo/customers?sort=x", headers={"X-API-Key": "k"}).status_code == 422


class TestOrderLookup:
    # Fictional data only (555 phone, made-up name/order) -- never paste real customers here.
    _NODE = {"id": "gid://shopify/Order/1", "name": "#1001", "createdAt": "2026-01-01T10:00:00Z",
             "tags": ["Entrega: 2026-01-02", "ocasion: aniversario"], "note": None,
             "customAttributes": [{"key": "Mensaje de tarjeta", "value": "Feliz aniversario"}],
             "lineItems": {"nodes": [{"title": "Rosas", "quantity": 1}]},
             "customer": {"id": "gid://shopify/Customer/1", "firstName": "Test", "phone": "+525500005555",
                          "smsMarketingConsent": None}}

    def test_returns_tags_and_masks_phone(self, redis):
        with patch("api.promo.order_lookup.shopify_gql", AsyncMock(return_value={"data": {"orders": {"nodes": [self._NODE]}}})) as g:
            out = client.get("/api/promo/order", params={"order": "1001"}).json()
        assert g.await_args.args[1] == {"q": "name:#1001"}
        assert out["tags"] == ["Entrega: 2026-01-02", "ocasion: aniversario"]
        assert out["attributes"] == {"Mensaje de tarjeta": "Feliz aniversario"}
        assert out["customer"]["phone_last4"] == "…5555" and "525500005555" not in str(out)

    def test_404_and_502(self, redis):
        with patch("api.promo.order_lookup.shopify_gql", AsyncMock(return_value={"data": {"orders": {"nodes": []}}})):
            assert client.get("/api/promo/order", params={"order": "1"}).status_code == 404
        with patch("api.promo.order_lookup.shopify_gql", AsyncMock(return_value={"errors": [{"message": "x"}]})):
            assert client.get("/api/promo/order", params={"order": "1"}).status_code == 502
