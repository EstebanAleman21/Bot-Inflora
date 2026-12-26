"""What the promo bot says to messages that are not an opt-out/opt-in. Fictional numbers only."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.promo import config, router as promo_router
from tests.test_promo_optin import FakeRedis

app = FastAPI()
app.include_router(promo_router.router)
client = TestClient(app)
PHONE = "5255000055001"


@pytest.fixture
def bot(monkeypatch):
    for k in ("PROMO_FREE_TEXT_REPLY", "PROMO_ORDERS_PHONE"):
        monkeypatch.delenv(k, raising=False)
    r = FakeRedis()
    reply = AsyncMock()
    optout = AsyncMock()
    with patch("api.promo.router.get_redis", return_value=r), \
         patch.object(promo_router, "_reply", reply), \
         patch("api.promo.router.writeback.optout_with_writeback", optout):
        yield reply, optout


def post(msg_type="text", **extra):
    msg = {"from": PHONE, "type": msg_type, **extra}
    if msg_type == "text" and "text" not in extra:
        msg["text"] = {"body": "hola quiero flores"}
    return client.post("/api/promo/webhook", json={"entry": [{"changes": [{"value": {"messages": [msg]}}]}]})


class TestConfig:
    def test_defaults_and_display(self, monkeypatch):
        monkeypatch.delenv("PROMO_FREE_TEXT_REPLY", raising=False)
        monkeypatch.delenv("PROMO_ORDERS_PHONE", raising=False)
        assert config.free_text_mode() == "redirect"
        assert config.orders_phone() == "528133877444" and config.orders_phone_display() == "+52 81 3387 7444"
        monkeypatch.setenv("PROMO_FREE_TEXT_REPLY", "nonsense")
        monkeypatch.setenv("PROMO_ORDERS_PHONE", "+52 (55) 5555 0000")
        assert config.free_text_mode() == "redirect" and config.orders_phone() == "525555550000"


class TestRedirect:
    def test_other_text_gets_the_orders_number_once_a_day(self, bot):
        reply, _ = bot
        assert post().status_code == 200
        reply.assert_awaited_once()
        text = reply.await_args.args[1]
        assert "+52 81 3387 7444" in text and "https://wa.me/528133877444" in text
        post(); post()
        assert reply.await_count == 1                              # no stream of replies to a chatty customer

    def test_media_messages_get_the_redirect_but_reactions_do_not(self, bot):
        reply, _ = bot
        post("image", image={"id": "x"})
        assert reply.await_count == 1
        reply.reset_mock()
        client.post("/api/promo/webhook", json={"entry": [{"changes": [{"value": {"messages": [
            {"from": "5255000055002", "type": "reaction", "reaction": {"emoji": "👍"}}]}}]}]})
        reply.assert_not_awaited()

    @pytest.mark.parametrize("word", ["BAJA", "stop", "Dejar de recibir"])
    def test_opt_out_words_are_still_honoured(self, bot, word):
        reply, optout = bot
        post(text={"body": word})
        optout.assert_awaited_once_with(PHONE, "whatsapp_keyword")
        assert reply.await_args.args[1] == promo_router.MSG_OPTED_OUT

    def test_the_template_button_opts_the_customer_out(self, bot):
        reply, optout = bot
        post("button", button={"text": "Dejar de recibir mensajes"})       # the exact button text on the templates
        optout.assert_awaited_once_with(PHONE, "whatsapp_keyword")
        assert reply.await_args.args[1] == promo_router.MSG_OPTED_OUT


class TestOtherModes:
    def test_silent_never_answers_free_text_but_still_honours_baja(self, bot, monkeypatch):
        monkeypatch.setenv("PROMO_FREE_TEXT_REPLY", "silent")
        reply, optout = bot
        post()
        reply.assert_not_awaited()
        post(text={"body": "baja"})
        optout.assert_awaited_once()
        assert reply.await_args.args[1] == promo_router.MSG_OPTED_OUT

    def test_help_keeps_the_old_text_every_time(self, bot, monkeypatch):
        monkeypatch.setenv("PROMO_FREE_TEXT_REPLY", "help")
        reply, _ = bot
        post(); post()
        assert [c.args[1] for c in reply.await_args_list] == [promo_router.MSG_HELP] * 2
