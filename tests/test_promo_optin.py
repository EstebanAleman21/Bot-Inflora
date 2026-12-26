"""Tests for api/promo (opt-in tracking + inbound webhook). No real Redis or WhatsApp calls."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.promo import optin
from api.promo import router as promo_router_mod


class FakeRedis:
    def __init__(self):
        self.kv, self.z = {}, {}

    async def get(self, k):
        return self.kv.get(k)

    async def set(self, k, v, ex=None, nx=False):
        if nx and k in self.kv:
            return None
        self.kv[k] = v
        return True

    async def zadd(self, k, m):
        self.z.setdefault(k, {}).update(m)

    async def rpush(self, k, v):
        self.kv.setdefault(k, []).append(v)

    async def lpop(self, k):
        lst = self.kv.get(k) or []
        return lst.pop(0) if lst else None

    async def llen(self, k):
        return len(self.kv.get(k) or [])

    async def incr(self, k):
        self.kv[k] = int(self.kv.get(k) or 0) + 1
        return self.kv[k]

    async def expire(self, k, seconds):
        return True

    async def delete(self, k):
        return 1 if self.kv.pop(k, None) is not None else 0

    async def lrange(self, k, a, b):
        return list(self.kv.get(k) or [])

    async def zrange(self, k, a, b):
        return [m for m, _ in sorted(self.z.get(k, {}).items(), key=lambda kv: kv[1])]


@pytest.fixture
def redis():
    r = FakeRedis()
    with patch("api.promo.optin.get_redis", return_value=r), \
         patch("api.promo.writeback.get_redis", return_value=r), \
         patch("api.promo.writeback.unsubscribe_in_shopify", AsyncMock(return_value={"customers": 0, "updated": 0})):
        yield r


class TestKeywords:
    @pytest.mark.parametrize("t", ["STOP", " stop ", "Baja", "BAJA!", "no más", "dejar de recibir",
                                   "Dejar de recibir mensajes", "dejar de recibir promociones.", "DEJAR DE RECIBIR MENSAJES"])
    def test_optout(self, t):
        assert optin.parse_keyword(t) == "optout"

    @pytest.mark.parametrize("t", ["ALTA", "alta.", "Suscribirme"])
    def test_optin(self, t):
        assert optin.parse_keyword(t) == "optin"

    @pytest.mark.parametrize("t", ["", "hola", "no puedo parar de ver tus flores", "dar de alta mi pedido", "stop it now"])
    def test_other_text_is_not_a_keyword(self, t):
        assert optin.parse_keyword(t) is None


class TestConsent:
    def test_normalize_phone(self):
        assert optin.normalize_phone("+52 (81) 1234-5678") == "528112345678"
        assert optin.normalize_phone("") == ""

    @pytest.mark.parametrize("raw", ["8112345678", "528112345678", "5218112345678", "+52 1 81 1234 5678"])
    def test_mexican_forms_collapse_to_one_key(self, raw):
        assert optin.normalize_phone(raw) == "528112345678"

    def test_non_mexican_untouched(self):
        assert optin.normalize_phone("+1 212 555 1234") == "12125551234"

    @pytest.mark.asyncio
    async def test_baja_from_legacy_521_form_matches_stored_consent(self, redis):
        await optin.record_optin("528112345678", "in_store")
        await optin.record_optout("5218112345678", "whatsapp_keyword")
        assert not await optin.is_sendable("528112345678")

    @pytest.mark.asyncio
    async def test_unknown_phone_is_not_sendable(self, redis):
        assert await optin.get_status("5218112345678") is None
        assert not await optin.is_sendable("5218112345678")

    @pytest.mark.asyncio
    async def test_optin_then_optout_keeps_history(self, redis):
        await optin.record_optin("+52 81 1234 5678", "in_store")
        assert await optin.is_sendable("528112345678")
        rec = await optin.record_optout("528112345678", "whatsapp_keyword")
        assert rec["status"] == "opted_out"
        assert not await optin.is_sendable("528112345678")
        assert [h["status"] for h in rec["history"]] == ["opted_in", "opted_out"]
        assert "528112345678" in redis.z[optin.OPTIN_INDEX]

    @pytest.mark.asyncio
    async def test_empty_phone_rejected(self, redis):
        with pytest.raises(ValueError):
            await optin.record_optin("abc", "import")


def _msg(phone, text):
    return {"entry": [{"changes": [{"value": {"messages": [
        {"from": phone, "type": "text", "text": {"body": text}}]}}]}]}


app = FastAPI()
app.include_router(promo_router_mod.router)
client = TestClient(app)


class TestWebhook:
    def test_verify_ok_and_bad_token(self):
        with patch.object(promo_router_mod, "PROMO_WA_VERIFY_TOKEN", "tok"):
            ok = client.get("/api/promo/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "tok", "hub.challenge": "42"})
            bad = client.get("/api/promo/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "x", "hub.challenge": "42"})
        assert (ok.status_code, ok.text) == (200, "42")
        assert bad.status_code == 403

    def test_verify_refused_when_token_unset(self):
        with patch.object(promo_router_mod, "PROMO_WA_VERIFY_TOKEN", ""):
            r = client.get("/api/promo/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "42"})
        assert r.status_code == 403

    def test_baja_opts_out_and_confirms(self, redis):
        send = AsyncMock()
        with patch.object(promo_router_mod, "send_text", send):
            r = client.post("/api/promo/webhook", json=_msg("5218112345678", "BAJA"))
        assert r.status_code == 200
        assert redis.kv[optin.OPTIN_KEY + "528112345678"].count("opted_out") >= 1
        assert send.await_args.args[1] == promo_router_mod.MSG_OPTED_OUT

    def test_alta_opts_in(self, redis):
        send = AsyncMock()
        with patch.object(promo_router_mod, "send_text", send):
            client.post("/api/promo/webhook", json=_msg("5218112345678", "alta"))
        assert '"status": "opted_in"' in redis.kv[optin.OPTIN_KEY + "528112345678"]

    def test_other_text_changes_nothing_and_sends_help_when_configured(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_FREE_TEXT_REPLY", "help")      # the default is "redirect" (tests/test_promo_freetext.py)
        send = AsyncMock()
        with patch.object(promo_router_mod, "send_text", send):
            client.post("/api/promo/webhook", json=_msg("5218112345678", "hola"))
        assert redis.kv == {}
        assert send.await_args.args[1] == promo_router_mod.MSG_HELP

    def test_garbage_payload_still_200(self):
        assert client.post("/api/promo/webhook", json={"x": 1}).status_code == 200
