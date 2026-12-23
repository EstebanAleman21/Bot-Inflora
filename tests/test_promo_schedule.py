"""Tests for the occasion reminder schedule. Fictional customers only (555 phones)."""
from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.promo import admin, occasions, optin, schedule
from tests.test_promo_optin import FakeRedis

TODAY = date(2026, 12, 23)


class TestOccasions:
    @pytest.mark.parametrize("tag,expected", [
        ("ocasion: cumpleaños", "cumpleanos"), ("ocasion: cumpleanos", "cumpleanos"),
        ("Ocasion: CUMPLEAÑOS", "cumpleanos"), ("ocasión: cumpleaños", "cumpleanos"),
        ("ocasion: cumpleanios", "cumpleanos"), ("ocasion: cumple", "cumpleanos"),
        ("ocasion: aniversario", "aniversario"), ("ocasion:  Aniversario ", "aniversario"),
        ("ocasion: otro", None), ("ocasion: condolencia", None), ("Entrega: 2026-12-22", None),
    ])
    def test_classify(self, tag, expected):
        assert occasions.classify(occasions.occasion_value([tag])) == expected

    def test_no_ocasion_tag(self):
        assert occasions.occasion_value(["Mismo dia", "VENTA TIENDA"]) is None

    def test_delivery_date_priority(self):
        assert occasions.delivery_date({"DATE": "2026-01-03"}, ["Entrega: 2026-01-09"], "2026-01-02T22:49:54Z") == (date(2026, 1, 3), "attribute")
        assert occasions.delivery_date({}, ["Entrega: 2026-01-09"], "2026-01-02T22:49:54Z") == (date(2026, 1, 9), "tag")
        assert occasions.delivery_date({"DATE": ""}, [], "2026-01-02T22:49:54Z") == (date(2026, 1, 2), "created_at")
        assert occasions.delivery_date({}, [], None) == (None, "none")

    def test_send_date_is_one_year_later_minus_3_days(self):
        assert occasions.send_date(date(2026, 1, 3)) == date(2026, 12, 31)
        assert occasions.send_date(date(2026, 1, 1)) == date(2026, 12, 29)
        assert occasions.send_date(date(2024, 2, 29)) == date(2025, 2, 25)   # Feb 29 -> Feb 28

    def test_clean_first_name(self):
        assert occasions.clean_first_name("JUAN GERARDO") == "Juan"
        assert occasions.clean_first_name("pablo") == "Pablo"
        assert occasions.clean_first_name("María José") == "María"
        assert occasions.clean_first_name("Rogelio (hijo)") == "Rogelio"
        assert occasions.clean_first_name("Evangelina Hauser") == "Evangelina"
        assert occasions.clean_first_name("Sra. Cordelia") == "Cordelia"
        assert occasions.clean_first_name("DR. juan") == "Juan"
        assert occasions.clean_first_name("(hijo)") is None
        assert occasions.clean_first_name("  ") is None and occasions.clean_first_name(None) is None

    def test_order_with_several_ocasion_tags(self):
        assert occasions.classify_tags(["ocasion: bride", "ocasion: aniversario"]) == ("aniversario", ["bride"])
        assert occasions.classify_tags(["ocasion: bride"]) == (None, ["bride"])
        assert occasions.classify_tags(["Mismo dia"]) == (None, [])


def order(num, tags, date_attr="2026-01-03", phone="+525500005551", name="Test", cid=1, created="2026-01-02T22:49:54Z",
          shop=None, customer=True, order_phone=None, billing=None, shipping=None, billing_name=None):
    return {"id": f"gid://shopify/Order/{num}", "name": f"#{num}", "createdAt": created, "tags": tags,
            "phone": order_phone, "billingAddress": {"phone": billing, "firstName": billing_name or name} if billing else None,
            "shippingAddress": {"phone": shipping} if shipping else None,
            "customAttributes": [{"key": "DATE", "value": date_attr}] if date_attr else [],
            "customer": {"id": f"gid://shopify/Customer/{cid}", "firstName": name, "phone": phone,
                         "smsMarketingConsent": shop} if customer else None}


def page(nodes, nxt=False, cur=None):
    return {"data": {"orders": {"pageInfo": {"hasNextPage": nxt, "endCursor": cur}, "nodes": nodes}}}


@pytest.fixture
def redis():
    r = FakeRedis()
    with patch("api.promo.optin.get_redis", return_value=r), patch("api.promo.schedule.get_redis", return_value=r):
        yield r


def gql(nodes):
    return patch.object(schedule, "shopify_gql", AsyncMock(return_value=page(nodes)))


class TestBuild:
    @pytest.mark.asyncio
    async def test_example_order_is_scheduled_for_dec_31(self, redis):
        with gql([order(9001, ["ocasion: cumpleaños"], name="Ana")]):
            r = await schedule.build(today=TODAY)
        e = r["entries"][0]
        assert (e["order"], e["occasion"], e["first_name"], e["delivery_date"], e["send_date"]) == \
               ("#9001", "cumpleanos", "Ana", "2026-01-03", "2026-12-31")
        assert r["counts"]["scheduled"] == 1

    @pytest.mark.asyncio
    async def test_both_spellings_and_both_occasions(self, redis):
        nodes = [order(1, ["ocasion: cumpleaños"], cid=1, phone="+525500005551"), order(2, ["ocasion: cumpleanos"], cid=2, phone="+525500005552"),
                 order(3, ["ocasion: aniversario"], cid=3, phone="+525500005553"), order(4, ["ocasion: otro"], cid=4, phone="+525500005554")]
        with gql(nodes):
            r = await schedule.build(today=TODAY, scan=True)
        assert sorted(e["occasion"] for e in r["entries"]) == ["aniversario", "cumpleanos", "cumpleanos"]
        assert r["other_occasions"] == {"otro": 1}

    @pytest.mark.asyncio
    async def test_no_phone_never_falls_back_to_recipient(self, redis):
        n = order(1, ["ocasion: cumpleaños"], phone=None)
        n["shippingAddress"] = {"phone": "+525500009999"}   # recipient's phone must be ignored
        with gql([n]):
            r = await schedule.build(today=TODAY)
        assert r["counts"]["no_phone"] == 1 and r["entries"] == []

    @pytest.mark.asyncio
    async def test_phone_fallback_order_then_billing_and_source_recorded(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_PHONE_FALLBACK", "on")
        nodes = [order(1, ["ocasion: cumpleaños"], phone=None, order_phone="+525500001111", cid=1),
                 order(2, ["ocasion: cumpleaños"], phone=None, billing="+525500002222", cid=2),
                 order(3, ["ocasion: cumpleaños"], phone="+525500003333", order_phone="+525500001112", cid=3)]
        with gql(nodes):
            r = await schedule.build(today=TODAY)
        assert {e["order"]: e["phone_source"] for e in r["entries"]} == {"#1": "order", "#2": "billing", "#3": "customer"}
        assert {e["order"]: e["phone"] for e in r["entries"]}["#3"] == "525500003333"   # customer phone wins

    @pytest.mark.asyncio
    async def test_fallback_phone_equal_to_shipping_phone_is_rejected_as_recipient(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_PHONE_FALLBACK", "on")
        nodes = [order(1, ["ocasion: cumpleaños"], phone=None, order_phone="5500004444", shipping="+52 55 0000 4444", cid=1),
                 order(2, ["ocasion: cumpleaños"], phone=None, shipping="+525500005555", cid=2)]   # only a recipient phone
        with gql(nodes):
            r = await schedule.build(today=TODAY)
        assert r["entries"] == [] and r["counts"]["recipient_phone"] == 1 and r["counts"]["no_phone"] == 1

    @pytest.mark.asyncio
    async def test_fallback_can_be_turned_off_and_reports_what_it_would_find(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_PHONE_FALLBACK", "off")
        with gql([order(1, ["ocasion: cumpleaños"], phone=None, order_phone="+525500001111")]):
            r = await schedule.build(today=TODAY)
        assert r["entries"] == [] and r["counts"]["no_phone"] == 1
        assert r["counts"]["no_phone_but_fallback_would_find_one"] == 1

    @pytest.mark.asyncio
    async def test_preview_lists_the_order_numbers_behind_each_phone_outcome(self, redis):
        nodes = [order(1, ["ocasion: cumpleaños"], phone=None, order_phone="+525500001111", cid=1),
                 order(2, ["ocasion: cumpleaños"], phone=None, billing="+525500002222", cid=2),
                 order(3, ["ocasion: cumpleaños"], phone="+525500003333", cid=3),
                 order(4, ["ocasion: cumpleaños"], phone=None, order_phone="5500004444", shipping="+525500004444", cid=4),
                 order(5, ["ocasion: cumpleaños"], phone=None, cid=5)]
        with gql(nodes):
            r = await schedule.build(today=TODAY)
        assert r["orders"] == {"phone_from_order": ["#1"], "phone_from_billing": ["#2"],
                               "recipient_phone": ["#4"], "billing_unverified": [], "no_phone": ["#5"],
                               "no_phone_but_fallback_would_find_one": []}
        assert (r["counts"]["phone_from_customer"], r["counts"]["phone_from_order"], r["counts"]["phone_from_billing"]) == (1, 1, 1)

    @pytest.mark.asyncio
    async def test_recoverable_orders_listed_when_fallback_is_off(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_PHONE_FALLBACK", "off")
        with gql([order(1, ["ocasion: cumpleaños"], phone=None, order_phone="+525500001111")]):
            r = await schedule.build(today=TODAY)
        assert r["orders"]["no_phone_but_fallback_would_find_one"] == ["#1"]

    @pytest.mark.asyncio
    async def test_billing_phone_needs_the_billing_address_to_be_in_the_buyers_name(self, redis):
        nodes = [order(1, ["ocasion: cumpleaños"], phone=None, name="Ana", billing="+525500001111", billing_name="Ana", cid=1),
                 order(2, ["ocasion: cumpleaños"], phone=None, name="Ana", billing="+525500002222", billing_name="Lupita", cid=2)]
        with gql(nodes):
            r = await schedule.build(today=TODAY)
        assert [e["order"] for e in r["entries"]] == ["#1"]
        assert r["orders"]["billing_unverified"] == ["#2"] and r["counts"]["billing_unverified"] == 1

    def test_billing_name_comparison_ignores_case_accents_and_surnames(self):
        o = {"customer": {"firstName": "José Luis"}, "billingAddress": {"firstName": "JOSE"}}
        assert schedule.billing_is_buyers(o) is True
        assert schedule.billing_is_buyers({"customer": {"firstName": "Ana"}, "billingAddress": {"firstName": None}}) is False
        assert schedule.billing_is_buyers({"customer": {"firstName": ""}, "billingAddress": {"firstName": ""}}) is False

    @pytest.mark.asyncio
    async def test_order_phone_is_still_accepted_without_a_name_check(self, redis):
        with gql([order(1, ["ocasion: cumpleaños"], phone=None, order_phone="+525500001111")]):
            r = await schedule.build(today=TODAY)
        assert r["entries"][0]["phone_source"] == "order"

    @pytest.mark.asyncio
    async def test_buyer_ordering_for_themselves_keeps_customer_phone(self, redis):
        with gql([order(1, ["ocasion: cumpleaños"], phone="+525500006666", shipping="+525500006666")]):
            r = await schedule.build(today=TODAY)
        assert r["entries"][0]["phone_source"] == "customer"

    @pytest.mark.asyncio
    async def test_skips_no_customer_no_name_and_window(self, redis):
        nodes = [order(1, ["ocasion: cumpleaños"], customer=False), order(2, ["ocasion: cumpleaños"], name="  ", cid=2),
                 order(3, ["ocasion: cumpleaños"], date_attr="2026-06-01", cid=3),     # send 2027-05-29: outside
                 order(4, ["ocasion: cumpleaños"], date_attr="2026-01-05", cid=4)]     # send 2027-01-02: inside (days=35)
        with gql(nodes):
            r = await schedule.build(today=TODAY)
        c = r["counts"]
        assert (c["no_customer"], c["no_name"], c["outside_window"], c["scheduled"]) == (1, 1, 1, 1)

    @pytest.mark.asyncio
    async def test_delivery_date_falls_back_to_entrega_tag(self, redis):
        with gql([order(1, ["ocasion: aniversario", "Entrega: 2026-01-03"], date_attr=None)]):
            r = await schedule.build(today=TODAY)
        assert r["entries"][0]["delivery_date_source"] == "tag"

    @pytest.mark.asyncio
    async def test_baja_and_shopify_unsubscribed_are_excluded(self, redis):
        await optin.record_optout("525500005551", "whatsapp_keyword")
        nodes = [order(1, ["ocasion: cumpleaños"], phone="+525500005551", cid=1),
                 order(2, ["ocasion: cumpleaños"], phone="+525500005552", cid=2,
                       shop={"marketingState": "UNSUBSCRIBED", "consentUpdatedAt": "2026-01-01T00:00:00Z"}),
                 order(3, ["ocasion: cumpleaños"], phone="+525500005553", cid=3,
                       shop={"marketingState": "NOT_SUBSCRIBED", "consentUpdatedAt": None})]
        with gql(nodes):
            r = await schedule.build(today=TODAY)
        assert r["counts"]["opted_out"] == 2 and [e["order"] for e in r["entries"]] == ["#3"]

    @pytest.mark.asyncio
    async def test_one_reminder_per_buyer_and_occasion(self, redis):
        nodes = [order(2, ["ocasion: cumpleaños"], date_attr="2026-01-04", cid=1),
                 order(1, ["ocasion: cumpleaños"], date_attr="2026-01-03", cid=1),
                 order(3, ["ocasion: aniversario"], date_attr="2026-01-03", cid=1)]
        with gql(nodes):
            r = await schedule.build(today=TODAY)
        assert [e["order"] for e in r["entries"]] == ["#1", "#3"] and r["counts"]["duplicate_customer"] == 1

    @pytest.mark.asyncio
    async def test_order_with_extra_ocasion_tag_is_still_scheduled(self, redis):
        with gql([order(1, ["ocasion: bride", "ocasion: aniversario"])]):
            r = await schedule.build(today=TODAY)
        assert r["counts"]["scheduled"] == 1 and r["entries"][0]["occasion"] == "aniversario"

    @pytest.mark.asyncio
    async def test_same_phone_on_two_profiles_gets_one_reminder(self, redis):
        nodes = [order(1, ["ocasion: cumpleaños"], phone="+525500006507", cid=1, name="Mavis", date_attr="2026-01-10"),
                 order(2, ["ocasion: cumpleaños"], phone="525500006507", cid=2, name="Valeria", date_attr="2026-01-26")]
        with gql(nodes):
            r = await schedule.build(today=TODAY)
        assert [e["order"] for e in r["entries"]] == ["#1"] and r["counts"]["duplicate_customer"] == 1

    @pytest.mark.asyncio
    async def test_same_phone_is_deduped_across_runs_too(self, redis):
        with gql([order(1, ["ocasion: cumpleaños"], phone="+525500006507", cid=1, date_attr="2026-01-03")]):
            await schedule.pull(today=TODAY)
        with gql([order(2, ["ocasion: cumpleaños"], phone="+525500006507", cid=2, date_attr="2026-01-06")]):
            r = await schedule.pull(today=date(2026, 12, 29))
        assert r["stored"]["duplicate_of_earlier_run"] == 1

    @pytest.mark.asyncio
    async def test_truncated_and_errors(self, redis):
        with patch.object(schedule, "shopify_gql", AsyncMock(return_value=page([], True, "c"))):
            assert (await schedule.build(today=TODAY, max_pages=1))["truncated"] is True
        with patch.object(schedule, "shopify_gql", AsyncMock(return_value={"errors": [{"message": "x"}]})):
            with pytest.raises(RuntimeError):
                await schedule.build(today=TODAY)

    @pytest.mark.asyncio
    async def test_search_query_window_and_tag_filter(self, redis):
        g = AsyncMock(return_value=page([]))
        with patch.object(schedule, "shopify_gql", g):
            await schedule.build(today=TODAY, days=35)
            await schedule.build(today=TODAY, days=35, scan=True)
        tagged, scanned = g.await_args_list[0].args[1]["q"], g.await_args_list[1].args[1]["q"]
        assert 'tag:"ocasion: cumpleaños"' in tagged and 'tag:"ocasion: cumpleanos"' in tagged and 'tag:"ocasion: aniversario"' in tagged
        assert "tag:" not in scanned
        assert "created_at:>=2025-09-27" in tagged     # 2025-12-26 delivery start minus 90 days
        assert "created_at:<=2026-01-31" in tagged     # last send 2027-01-27 -> delivery 2026-01-30, +1 day


class TestPull:
    @pytest.mark.asyncio
    async def test_stores_and_is_idempotent(self, redis):
        with gql([order(9001, ["ocasion: cumpleaños"], name="Ana")]):
            first = await schedule.pull(today=TODAY)
            second = await schedule.pull(today=TODAY)
        assert first["stored"]["saved"] == 1 and second["stored"]["saved"] == 1
        stored = await schedule.list_stored()
        assert len(stored) == 1 and stored[0]["order"] == "#9001" and stored[0]["phone_last4"] == "5551"
        assert "phone" not in stored[0] and "phone" not in first["entries"][0]

    @pytest.mark.asyncio
    async def test_sent_entries_are_never_overwritten(self, redis):
        with gql([order(9001, ["ocasion: cumpleaños"])]):
            await schedule.pull(today=TODAY)
            import json
            e = json.loads(redis.kv[schedule.ENTRY + "9001"]); e["status"] = "sent"
            redis.kv[schedule.ENTRY + "9001"] = json.dumps(e)
            r = await schedule.pull(today=TODAY)
        assert r["stored"]["kept_existing"] == 1 and json.loads(redis.kv[schedule.ENTRY + "9001"])["status"] == "sent"

    @pytest.mark.asyncio
    async def test_second_order_of_same_buyer_is_not_scheduled_later(self, redis):
        with gql([order(1, ["ocasion: cumpleaños"], date_attr="2026-01-03", cid=7)]):
            await schedule.pull(today=TODAY)
        with gql([order(2, ["ocasion: cumpleaños"], date_attr="2026-01-06", cid=7)]):   # appears in a later run
            r = await schedule.pull(today=date(2026, 12, 29))
        assert r["stored"]["duplicate_of_earlier_run"] == 1          # Dec 31 vs Jan 3: across new year
        assert [e["order"] for e in await schedule.list_stored()] == ["#1"]

    @pytest.mark.asyncio
    async def test_far_apart_reminders_of_same_buyer_are_both_kept(self, redis):
        with gql([order(1, ["ocasion: cumpleaños"], date_attr="2026-01-03", cid=7)]):
            await schedule.pull(today=TODAY)
        with gql([order(2, ["ocasion: cumpleaños"], date_attr="2026-03-20", cid=7)]):   # 80 days later
            r = await schedule.pull(today=date(2027, 3, 1))
        assert r["stored"]["saved"] == 1 and len(await schedule.list_stored()) == 2

    @pytest.mark.asyncio
    async def test_cancelling_frees_the_slot_for_the_buyers_other_order(self, redis):
        with gql([order(1, ["ocasion: cumpleaños"], date_attr="2026-01-03", cid=7)]):
            await schedule.pull(today=TODAY)
        await schedule.cancel("#1")
        with gql([order(2, ["ocasion: cumpleaños"], date_attr="2026-01-06", cid=7)]):
            r = await schedule.pull(today=date(2026, 12, 29))
        assert r["stored"]["saved"] == 1

    @pytest.mark.asyncio
    async def test_cancel(self, redis):
        with gql([order(9001, ["ocasion: cumpleaños"])]):
            await schedule.pull(today=TODAY)
        assert await schedule.cancel("#9001") is True and await schedule.cancel("999") is False
        assert (await schedule.list_stored(status="cancelled"))[0]["order"] == "#9001"
        assert await schedule.list_stored(status="scheduled") == []


app = FastAPI()
app.include_router(admin.router)
client = TestClient(app)


class TestEndpoints:
    def test_preview_and_pull_and_list_and_cancel(self, redis):
        n = [order(9001, ["ocasion: cumpleaños"], name="Ana")]
        with gql(n), patch.object(schedule, "local_today", return_value=TODAY):
            prev = client.get("/api/promo/schedule/preview").json()
            assert prev["counts"]["scheduled"] == 1 and "phone" not in prev["entries"][0] and redis.kv == {}
            assert client.post("/api/promo/schedule/pull").json()["stored"]["saved"] == 1
        assert client.get("/api/promo/schedule?status=scheduled").json()["count"] == 1
        assert client.post("/api/promo/schedule/cancel", params={"order": "#9001"}).status_code == 200
        assert client.post("/api/promo/schedule/cancel", params={"order": "5"}).status_code == 404

    def test_shopify_error_is_502(self, redis):
        with patch.object(schedule, "shopify_gql", AsyncMock(return_value={"errors": [{"message": "x"}]})):
            assert client.get("/api/promo/schedule/preview").status_code == 502

    def test_cron_endpoint_needs_secret(self, redis, monkeypatch):
        monkeypatch.delenv("CRON_SECRET", raising=False)
        assert client.get("/api/promo/cron/pull").status_code == 503
        monkeypatch.setenv("CRON_SECRET", "s")
        assert client.get("/api/promo/cron/pull").status_code == 401
        assert client.get("/api/promo/cron/pull", headers={"Authorization": "Bearer wrong"}).status_code == 401
        with gql([]):
            assert client.get("/api/promo/cron/pull", headers={"Authorization": "Bearer s"}).status_code == 200


class TestPhoneAudit:
    @pytest.mark.asyncio
    async def test_fallback_is_on_by_default(self, redis, monkeypatch):
        monkeypatch.delenv("PROMO_PHONE_FALLBACK", raising=False)
        with gql([order(1, ["ocasion: cumpleaños"], phone=None, order_phone="+525500001111")]):
            r = await schedule.build(today=TODAY)
        assert r["entries"][0]["phone_source"] == "order"

    @pytest.mark.asyncio
    async def test_month_audit_answers_whose_number_each_field_holds(self, redis):
        def o(n, cust, order_ph, bill, ship, tags=("ocasion: otro",)):
            return order(n, list(tags), phone=cust, order_phone=order_ph, billing=bill, shipping=ship, cid=n)
        nodes = [  # buyer and recipient differ: order phone = buyer (x2), = recipient (x1)
            o(1, "+525500000001", "+525500000001", None, "+525500000101"),
            o(2, "+525500000002", "+525500000002", "+525500000002", "+525500000102"),
            o(3, "+525500000003", "+525500000103", None, "+525500000103"),
            # no customer phone: order phone present and different from shipping (looks like buyer)
            o(4, None, "+525500000004", None, "+525500000104"),
            o(5, None, None, None, "+525500000105"),
        ]
        g = AsyncMock(return_value=page(nodes))
        with patch.object(schedule, "shopify_gql", g):
            out = await schedule.phone_audit(month="2026-11")
        assert g.await_args.args[1]["q"] == "created_at:>=2026-11-01 created_at:<=2026-11-30"
        st = out["stats"]
        assert out["scope"] == "2026-11" and st["orders"] == 5      # no occasion filter in month mode
        assert st["buyer_and_recipient_phones_differ"] == 3
        assert (st["order_is_buyer"], st["order_is_recipient"], st["order_is_neither"]) == (2, 1, 0)
        assert (st["billing_present"], st["billing_is_buyer"]) == (1, 1)
        assert st["no_customer_phone"] == 2 and st["nocust_order_present"] == 1
        assert st["nocust_order_is_recipient"] == 0 and st["nocust_no_fallback_phone_at_all"] == 1
        assert "5500000001" not in str(out["sample"][0]["phones_last4"])   # last 4 only
        assert out["orders"]["order_phone_is_recipient"] == ["#3"]
        assert out["orders"]["no_customer_phone_order_phone_present"] == ["#4"]
        assert out["orders"]["no_customer_phone_and_nothing_to_fall_back_on"] == ["#5"]

    @pytest.mark.asyncio
    async def test_stats_and_sample_show_last4_only(self, redis, monkeypatch):
        monkeypatch.delenv("PROMO_PHONE_FALLBACK", raising=False)
        nodes = [order(1, ["ocasion: cumpleaños"], phone=None, order_phone="+525500001111", shipping="+525500001111", cid=1),
                 order(2, ["ocasion: cumpleaños"], phone=None, order_phone="+525500002222", shipping="+525500009999", billing="+525500002222", cid=2),
                 order(3, ["ocasion: cumpleaños"], phone="+525500003333", order_phone="+525500003333", cid=3),
                 order(4, ["ocasion: otro"], cid=4)]
        with gql(nodes):
            out = await schedule.phone_audit(today=TODAY)
        st = out["stats"]
        assert st["orders"] == 3 and st["customer_phone"] == 1 and st["order_phone"] == 3
        assert st["no_customer_phone"] == 2 and st["nocust_order_present"] == 2
        assert st["nocust_order_is_recipient"] == 1 and st["nocust_order_equals_billing"] == 1
        s1, s2 = out["sample"][0], out["sample"][1]
        assert s1["phones_last4"] == {"customer": None, "order": "1111", "billing": None, "shipping": "1111"}
        assert s1["fallback_would_pick"]["reason"] == "recipient_phone"
        assert s2["fallback_would_pick"] == {"source": "order", "last4": "2222"}
        assert "5500001111" not in str(out)

    def test_endpoint(self, redis):
        with gql([order(1, ["ocasion: cumpleaños"])]), patch.object(schedule, "local_today", return_value=TODAY):
            out = client.get("/api/promo/schedule/phone-audit").json()
        assert out["stats"]["orders"] == 1
