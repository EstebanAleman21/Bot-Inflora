"""Delivery statuses and template-button replies on the promo webhook. Fictional data only."""
from __future__ import annotations

import json
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.promo import admin, delivery, router as promo_router, schedule, sender
from tests.test_promo_optin import FakeRedis

TODAY = date(2026, 12, 23)

app = FastAPI()
app.include_router(promo_router.router)
app.include_router(admin.router)
client = TestClient(app)


@pytest.fixture
def redis(monkeypatch):
    monkeypatch.delenv("PROMO_API_KEY", raising=False)
    monkeypatch.delenv("ORDERS_API_KEY", raising=False)
    r = FakeRedis()
    with patch("api.promo.delivery.get_redis", return_value=r), \
         patch("api.promo.sender.get_redis", return_value=r), \
         patch("api.promo.delivery.schedule.local_today", return_value=TODAY), \
         patch("api.promo.sender.schedule.local_today", return_value=TODAY):
        yield r


def payload(**value):
    return {"entry": [{"changes": [{"value": value}]}]}


FAILED = {"id": "wamid.AAA", "status": "failed", "recipient_id": "5255000055001", "timestamp": "1",
          "errors": [{"code": 131042, "title": "Business eligibility payment issue",
                      "message": "x", "error_data": {"details": "Payment method missing"}}]}
DELIVERED = {"id": "wamid.BBB", "status": "delivered", "recipient_id": "5255000055002",
             "pricing": {"category": "marketing", "billable": True}}


class TestStatuses:
    def test_failed_and_delivered_statuses_are_stored_with_masked_phones(self, redis):
        r = client.post("/api/promo/webhook", json=payload(statuses=[FAILED, DELIVERED]))
        assert r.status_code == 200
        rows = [json.loads(x) for x in redis.kv[delivery.STATUS_LOG + "2026-12-23"]]
        assert [x["status"] for x in rows] == ["failed", "delivered"]
        assert rows[0]["errors"] == [{"code": 131042, "title": "Business eligibility payment issue",
                                      "detail": "Payment method missing"}]
        assert rows[0]["to_last4"] == "5001" and rows[1]["category"] == "marketing"
        assert "5255000055001" not in json.dumps(rows)

    @pytest.mark.asyncio
    async def test_endpoint_joins_a_status_to_its_order_and_can_filter_failures(self, redis):
        await redis.rpush(sender.LOG + "2026-12-23", json.dumps(
            {"order": "#1001", "template": "recordatorio_cumpleanos_v1", "mode": "test", "wamid": "wamid.AAA", "ok": True}))
        client.post("/api/promo/webhook", json=payload(statuses=[FAILED, DELIVERED]))
        every = client.get("/api/promo/send/statuses").json()
        assert every["counts"] == {"failed": 1, "delivered": 1}
        failed = client.get("/api/promo/send/statuses?only_failed=true").json()["rows"]
        assert len(failed) == 1 and failed[0]["order"] == "#1001" and failed[0]["template"] == "recordatorio_cumpleanos_v1"
        assert failed[0]["errors"][0]["code"] == 131042

    def test_a_status_event_does_not_trigger_a_reply(self, redis):
        with patch.object(promo_router, "_reply", AsyncMock()) as reply:
            client.post("/api/promo/webhook", json=payload(statuses=[DELIVERED]))
        reply.assert_not_awaited()


class TestTemplateButton:
    def test_template_quick_reply_button_is_handled_as_an_opt_out(self, redis):
        msg = {"from": "5255000055003", "type": "button", "button": {"payload": "x", "text": "Dejar de recibir"}}
        with patch.object(promo_router, "handle_inbound", AsyncMock()) as handle:
            r = client.post("/api/promo/webhook", json=payload(messages=[msg]))
        assert r.status_code == 200
        handle.assert_awaited_once_with("5255000055003", "Dejar de recibir")

    def test_button_tap_reaches_the_opt_out_flow_end_to_end(self, redis):
        msg = {"from": "5255000055003", "type": "button", "button": {"text": "Dejar de recibir"}}
        with patch("api.promo.router.writeback.optout_with_writeback", AsyncMock()) as opt, \
             patch.object(promo_router, "_reply", AsyncMock()) as reply:
            client.post("/api/promo/webhook", json=payload(messages=[msg]))
        opt.assert_awaited_once_with("5255000055003", "whatsapp_keyword")
        assert reply.await_args.args[1] == promo_router.MSG_OPTED_OUT
