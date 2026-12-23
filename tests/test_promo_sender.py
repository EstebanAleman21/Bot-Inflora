"""Tests for the promo send job. Fictional customers only (555 phones)."""
from __future__ import annotations

import json
from datetime import date
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.promo import admin, schedule, sender
from tests.test_promo_optin import FakeRedis

TODAY = date(2026, 12, 23)
TESTERS = "525500009001,+52 55 0000 9002,5500009003"


@pytest.fixture
def redis(monkeypatch):
    for k in ("PROMO_SENDING_ENABLED", "PROMO_TEST_PHONES", "PROMO_DAILY_CAP", "PROMO_MAX_LATE_DAYS",
              "PROMO_TEMPLATES_CUMPLEANOS", "PROMO_TEMPLATES_ANIVERSARIO", "PROMO_TEMPLATE_LANG"):
        monkeypatch.delenv(k, raising=False)
    r = FakeRedis()
    send = AsyncMock(return_value={"messages": [{"id": "wamid.TEST"}]})
    check = AsyncMock(return_value={"sendable": True, "reason": "no_objection"})
    with patch("api.promo.sender.get_redis", return_value=r), \
         patch("api.promo.sender.send_template", send), \
         patch("api.promo.sender.consent.check", check):
        r.send, r.check = send, check
        yield r


async def seed(r, n, send="2026-12-23", occasion="cumpleanos", name="Ana", status="scheduled"):
    order = str(1000 + n)
    e = {"order": f"#{order}", "customer_id": f"gid://shopify/Customer/{n}", "first_name": name,
         "phone": f"52550000550{n}", "occasion": occasion, "phone_source": "customer",
         "delivery_date": "2025-12-26", "delivery_date_source": "attribute",
         "send_date": send, "status": status}
    await r.set(schedule.ENTRY + order, json.dumps(e))
    await r.zadd(schedule.INDEX, {order: schedule._score(date.fromisoformat(send))})
    return order


def entry(r, order):
    return json.loads(r.kv[schedule.ENTRY + order])


def sent_to(r):
    return [c.args[0] for c in r.send.await_args_list]


class TestConfig:
    def test_test_phones_parsing(self, monkeypatch):
        monkeypatch.setenv("PROMO_TEST_PHONES", "525500009001, +52 55 0000 9002;5500009003,525500009001,123")
        phones, bad = sender.test_phones()
        assert phones == ["525500009001", "525500009002", "525500009003"] and bad == 1

    @pytest.mark.parametrize("val,live", [("on", True), ("TRUE", True), ("1", True), ("yes", True),
                                          ("off", False), ("", False), ("enabled", False), ("0", False)])
    def test_only_explicit_on_is_live(self, monkeypatch, val, live):
        monkeypatch.setenv("PROMO_SENDING_ENABLED", val)
        assert sender.live_enabled() is live

    def test_mode_follows_the_flags(self, monkeypatch):
        assert sender.current_mode() == "dry_run"
        monkeypatch.setenv("PROMO_TEST_PHONES", TESTERS)
        assert sender.current_mode() == "test"
        monkeypatch.setenv("PROMO_SENDING_ENABLED", "on")
        assert sender.current_mode() == "live"

    def test_template_choice_is_stable_and_respects_novar(self, monkeypatch):
        monkeypatch.setenv("PROMO_TEMPLATES_CUMPLEANOS", "c1, c2:novar ,c3")
        assert sender.templates_for("cumpleanos") == [("c1", True, True), ("c2", False, True), ("c3", True, True)]
        assert sender.choose_template("#1007", "cumpleanos") == sender.choose_template("1007", "cumpleanos")
        picks = {sender.choose_template(f"#{n}", "cumpleanos")[0] for n in range(1000, 1060)}
        assert picks == {"c1", "c2", "c3"}
        assert sender.choose_template("#1", "aniversario") is None

    def test_flags_and_header_image_settings(self, monkeypatch):
        monkeypatch.setenv("PROMO_TEMPLATES_ANIVERSARIO", "a1:noimg:novar, a2")
        assert sender.templates_for("aniversario") == [("a1", False, False), ("a2", True, True)]
        monkeypatch.setenv("PROMO_HEADER_IMAGE_URL", "https://cdn.example.com/all.jpg")
        assert sender.header_image_url("cumpleanos") == "https://cdn.example.com/all.jpg"
        monkeypatch.setenv("PROMO_HEADER_IMAGE_CUMPLEANOS", "https://cdn.example.com/cumple.jpg")
        assert sender.header_image_url("cumpleanos") == "https://cdn.example.com/cumple.jpg"
        assert sender.header_image_url("aniversario") == "https://cdn.example.com/all.jpg"
        monkeypatch.setenv("PROMO_IMAGE_A2", "https://cdn.example.com/a2.jpg")               # per template wins
        assert sender.header_image_url("aniversario", "a2") == "https://cdn.example.com/a2.jpg"
        assert sender.header_image_url("aniversario", "a1") == "https://cdn.example.com/all.jpg"
        monkeypatch.setenv("PROMO_HEADER_IMAGE_URL", "http://insecure.example.com/x.jpg")   # not https: ignored
        assert sender.header_image_url("aniversario") is None

    def test_base_url_builds_the_link_from_the_template_name(self, monkeypatch):
        monkeypatch.setenv("PROMO_IMAGE_BASE_URL", "https://bot.example.com/promo/")      # trailing slash is fine
        assert sender.header_image_url("cumpleanos", "recordatorio_cumpleanos_v1") == \
            "https://bot.example.com/promo/recordatorio_cumpleanos_v1.jpg"
        monkeypatch.setenv("PROMO_IMAGE_BASE_URL", "https://bot.example.com/promo")
        monkeypatch.setenv("PROMO_IMAGE_EXT", ".PNG")
        assert sender.header_image_url("aniversario", "recordatorio_aniversario_v7") == \
            "https://bot.example.com/promo/recordatorio_aniversario_v7.png"
        monkeypatch.setenv("PROMO_IMAGE_RECORDATORIO_ANIVERSARIO_V7", "https://other.example.com/x.jpg")   # override wins
        assert sender.header_image_url("aniversario", "recordatorio_aniversario_v7") == "https://other.example.com/x.jpg"
        monkeypatch.setenv("PROMO_HEADER_IMAGE_URL", "https://cdn.example.com/all.jpg")
        assert sender.header_image_url("aniversario") == "https://cdn.example.com/all.jpg"      # no template: base not used
        monkeypatch.setenv("PROMO_IMAGE_RECORDATORIO_CUMPLEANOS_V1", "https://cdn.example.com/v1.jpg")
        assert sender.header_image_url("cumpleanos", "recordatorio_cumpleanos_v1") == "https://cdn.example.com/v1.jpg"


class TestDryRun:
    @pytest.mark.asyncio
    async def test_default_sends_nothing_and_changes_nothing(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_TEMPLATES_CUMPLEANOS", "c1")
        o = await seed(redis, 1)
        r = await sender.run(today=TODAY)
        assert r["mode"] == "dry_run" and r["would_send"] == 1 and r["sent"] == 0
        redis.send.assert_not_awaited()
        assert entry(redis, o)["status"] == "scheduled"

    @pytest.mark.asyncio
    async def test_dry_run_flag_is_respected_even_when_live(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_SENDING_ENABLED", "on")
        monkeypatch.setenv("PROMO_TEMPLATES_CUMPLEANOS", "c1")
        o = await seed(redis, 1)
        r = await sender.run(dry_run=True, today=TODAY)
        assert r["mode"] == "live" and r["would_send"] == 1
        redis.send.assert_not_awaited()
        assert entry(redis, o)["status"] == "scheduled" and (sender.CLAIM + o) not in redis.kv


class TestTestMode:
    @pytest.mark.asyncio
    async def test_one_promo_per_test_number_to_the_testers_not_the_buyers(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_TEST_PHONES", TESTERS)
        monkeypatch.setenv("PROMO_TEMPLATES_CUMPLEANOS", "c1")
        orders = [await seed(redis, n) for n in range(1, 6)]
        r = await sender.run(today=TODAY)
        assert r["mode"] == "test" and r["sent"] == 3 and r["budget"] == 3
        assert sent_to(redis) == ["525500009001", "525500009002", "525500009003"]
        assert not any(p.startswith("52550000550") for p in sent_to(redis))
        assert all(entry(redis, o)["status"] == "scheduled" for o in orders)    # nothing consumed
        assert [x["order"] for x in r["results"]] == ["#1001", "#1002", "#1003"]

    @pytest.mark.asyncio
    async def test_next_run_moves_on_to_new_reminders_unless_repeat(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_TEST_PHONES", "525500009001,525500009002")
        monkeypatch.setenv("PROMO_TEMPLATES_CUMPLEANOS", "c1")
        for n in range(1, 4):
            await seed(redis, n)
        await sender.run(today=TODAY)
        r2 = await sender.run(today=TODAY)
        assert [x["order"] for x in r2["results"]] == ["#1003"]
        assert r2["skipped"]["already_sent_to_test_numbers"] == 2
        r3 = await sender.run(today=TODAY, repeat_test=True)
        assert [x["order"] for x in r3["results"]] == ["#1001", "#1002"]     # repeat_test starts over for the testers

    @pytest.mark.asyncio
    async def test_upcoming_reminders_are_used_in_test_mode_only(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_TEST_PHONES", "525500009001")
        monkeypatch.setenv("PROMO_TEMPLATES_CUMPLEANOS", "c1")
        await seed(redis, 1, send="2026-12-30")
        assert (await sender.run(today=TODAY))["sent"] == 1                       # test: any day works
        assert (await sender.run(today=TODAY, include_upcoming=False, repeat_test=True))["sent"] == 0
        monkeypatch.setenv("PROMO_SENDING_ENABLED", "on")
        assert (await sender.run(today=TODAY))["sent"] == 0                       # live: not due yet

    @pytest.mark.asyncio
    async def test_opted_out_buyer_is_skipped_in_test_mode_too(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_TEST_PHONES", "525500009001")
        monkeypatch.setenv("PROMO_TEMPLATES_CUMPLEANOS", "c1")
        await seed(redis, 1)
        o2 = await seed(redis, 2)
        redis.check.side_effect = [{"sendable": False, "reason": "opted_out_via_local"},
                                   {"sendable": True, "reason": "no_objection"}]
        r = await sender.run(today=TODAY)
        assert [x["order"] for x in r["results"]] == ["#1002"] and r["skipped"] == {"opted_out": 1}
        assert entry(redis, o2)["status"] == "scheduled"


class TestLive:
    @pytest.fixture(autouse=True)
    def live(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_SENDING_ENABLED", "on")
        monkeypatch.setenv("PROMO_TEST_PHONES", "525500009001")          # must be ignored
        monkeypatch.setenv("PROMO_TEMPLATES_CUMPLEANOS", "c1")
        monkeypatch.setenv("PROMO_TEMPLATES_ANIVERSARIO", "a1:novar")

    @pytest.mark.asyncio
    async def test_sends_to_the_real_buyer_with_name_and_marks_sent_once(self, redis):
        o = await seed(redis, 1, name="Ana")
        r = await sender.run(today=TODAY)
        assert r["mode"] == "live" and r["sent"] == 1
        redis.send.assert_awaited_once()
        args = redis.send.await_args
        assert args.args[:4] == ("525500005501", "c1", "es_MX", ["Ana"])
        e = entry(redis, o)
        assert e["status"] == "sent" and e["wamid"] == "wamid.TEST" and e["template"] == "c1"
        assert (await sender.run(today=TODAY))["sent"] == 0                         # never twice
        assert redis.send.await_count == 1

    @pytest.mark.asyncio
    async def test_image_header_is_sent_when_configured_and_skipped_with_noimg(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_HEADER_IMAGE_URL", "https://cdn.example.com/all.jpg")
        await seed(redis, 1)                                                          # cumpleanos: c1, has an image
        await seed(redis, 2, occasion="aniversario")                                  # aniversario: a1:novar (image too)
        monkeypatch.setenv("PROMO_TEMPLATES_ANIVERSARIO", "a1:novar:noimg")           # ...unless flagged
        await sender.run(today=TODAY)
        by_template = {c.args[1]: c.kwargs["header_image_url"] for c in redis.send.await_args_list}
        assert by_template == {"c1": "https://cdn.example.com/all.jpg", "a1": None}

    @pytest.mark.asyncio
    async def test_each_template_gets_its_own_image(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_TEMPLATES_CUMPLEANOS", "c1,c2,c3")
        monkeypatch.setenv("PROMO_IMAGE_C1", "https://cdn.example.com/1.jpg")
        monkeypatch.setenv("PROMO_IMAGE_C2", "https://cdn.example.com/2.jpg")
        monkeypatch.setenv("PROMO_IMAGE_C3", "https://cdn.example.com/3.jpg")
        for n in range(1, 13):
            await seed(redis, n % 10 + 10 * (n // 10))        # distinct orders, all cumpleanos
        monkeypatch.setenv("PROMO_DAILY_CAP", "100")
        await sender.run(today=TODAY)
        seen = {c.args[1]: c.kwargs["header_image_url"] for c in redis.send.await_args_list}
        assert seen == {"c1": "https://cdn.example.com/1.jpg", "c2": "https://cdn.example.com/2.jpg",
                        "c3": "https://cdn.example.com/3.jpg"}

    @pytest.mark.asyncio
    async def test_no_image_link_configured_sends_no_header(self, redis):
        await seed(redis, 1)
        await sender.run(today=TODAY)
        assert redis.send.await_args.kwargs["header_image_url"] is None

    @pytest.mark.asyncio
    async def test_novar_template_sends_no_parameters(self, redis):
        await seed(redis, 1, occasion="aniversario")
        await sender.run(today=TODAY)
        assert redis.send.await_args.args[3] is None and redis.send.await_args.args[1] == "a1"

    @pytest.mark.asyncio
    async def test_opted_out_right_before_sending_is_not_sent(self, redis):
        o = await seed(redis, 1)
        redis.check.return_value = {"sendable": False, "reason": "opted_out_via_local"}
        r = await sender.run(today=TODAY)
        redis.send.assert_not_awaited()
        assert r["skipped"] == {"opted_out": 1} and entry(redis, o)["status"] == "skipped_optout"

    @pytest.mark.asyncio
    async def test_consent_check_error_fails_closed(self, redis):
        o = await seed(redis, 1)
        redis.check.side_effect = RuntimeError("shopify down")
        r = await sender.run(today=TODAY)
        redis.send.assert_not_awaited()
        assert r["skipped"] == {"consent_check_failed": 1} and entry(redis, o)["status"] == "scheduled"

    @pytest.mark.asyncio
    async def test_daily_cap_limits_the_run_and_the_next_one(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_DAILY_CAP", "2")
        for n in range(1, 5):
            await seed(redis, n)
        assert (await sender.run(today=TODAY))["sent"] == 2
        r2 = await sender.run(today=TODAY)
        assert r2["sent"] == 0 and r2["budget"] == 0
        assert redis.send.await_count == 2

    @pytest.mark.asyncio
    async def test_failure_is_retried_then_given_up_after_three_attempts(self, redis):
        o = await seed(redis, 1)
        resp = httpx.Response(400, text='{"error":"template not approved"}', request=httpx.Request("POST", "http://x"))
        redis.send.side_effect = httpx.HTTPStatusError("bad", request=resp.request, response=resp)
        for expected in ("scheduled", "scheduled", "failed"):
            r = await sender.run(today=TODAY)
            assert r["failed"] == 1 and "template not approved" in r["results"][0]["error"]
            assert entry(redis, o)["status"] == expected
        assert entry(redis, o)["attempts"] == 3
        assert (await sender.run(today=TODAY))["failed"] == 0                      # no 4th try

    @pytest.mark.asyncio
    async def test_a_reminder_claimed_by_an_overlapping_run_is_not_sent_again(self, redis):
        o = await seed(redis, 1)
        await redis.set(sender.CLAIM + o, "1")
        r = await sender.run(today=TODAY)
        redis.send.assert_not_awaited() and None
        assert r["skipped"] == {"already_claimed": 1}

    @pytest.mark.asyncio
    async def test_reminders_past_the_late_window_are_marked_missed_not_sent(self, redis):
        o = await seed(redis, 1, send="2026-12-19")                                  # 4 days late, window is 2
        r = await sender.run(today=TODAY)
        redis.send.assert_not_awaited()
        assert r["skipped"] == {"too_late": 1} and entry(redis, o)["status"] == "missed"

    @pytest.mark.asyncio
    async def test_missing_template_for_an_occasion_skips_without_crashing(self, redis, monkeypatch):
        monkeypatch.delenv("PROMO_TEMPLATES_ANIVERSARIO")
        o = await seed(redis, 1, occasion="aniversario")
        r = await sender.run(today=TODAY)
        assert r["skipped"] == {"no_template_configured": 1} and entry(redis, o)["status"] == "scheduled"

    @pytest.mark.asyncio
    async def test_cancelled_and_already_sent_reminders_are_ignored(self, redis):
        await seed(redis, 1, status="cancelled")
        await seed(redis, 2, status="sent")
        r = await sender.run(today=TODAY)
        assert r["sent"] == 0 and r["skipped"] == {}


class TestWhatsAppPayload:
    @pytest.mark.asyncio
    async def test_template_payload_has_header_image_then_body(self):
        from api.common import whatsapp
        with patch.object(whatsapp, "_wa_post", AsyncMock(return_value={})) as post:
            await whatsapp.send_template("525500009001", "c1", "es_MX", ["Ana"],
                                         header_image_url="https://cdn.example.com/a.jpg")
            await whatsapp.send_template("525500009001", "c2", "es_MX")
        with_all, bare = (c.args[0]["template"] for c in post.await_args_list)
        assert with_all["components"] == [
            {"type": "header", "parameters": [{"type": "image", "image": {"link": "https://cdn.example.com/a.jpg"}}]},
            {"type": "body", "parameters": [{"type": "text", "text": "Ana"}]}]
        assert "components" not in bare and bare["language"] == {"code": "es_MX"}


class TestStatusAndLog:
    @pytest.mark.asyncio
    async def test_status_masks_numbers_and_warns_about_gaps(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_TEST_PHONES", "525500009001,12")
        monkeypatch.setenv("PROMO_TEMPLATES_CUMPLEANOS", "c1")
        s = await sender.status(today=TODAY)
        assert s["mode"] == "test" and s["test_phones_last4"] == ["9001"]
        assert "525500009001" not in json.dumps(s)
        assert any("aniversario" in w for w in s["warnings"]) and any("unusable" in w for w in s["warnings"])
        assert any("image for template c1" in w and "PROMO_IMAGE_C1" in w for w in s["warnings"])
        assert s["header_image_set"] == {"c1": False}

    @pytest.mark.asyncio
    async def test_log_records_each_attempt_with_masked_phone(self, redis, monkeypatch):
        monkeypatch.setenv("PROMO_TEST_PHONES", "525500009001")
        monkeypatch.setenv("PROMO_TEMPLATES_CUMPLEANOS", "c1")
        await seed(redis, 1)
        await sender.run(today=TODAY)
        rows = await sender.read_log(TODAY)
        assert len(rows) == 1 and rows[0]["ok"] is True and rows[0]["to_last4"] == "9001"
        assert "525500009001" not in json.dumps(rows)


from api.promo import router as promo_router   # noqa: E402

app = FastAPI()
app.include_router(admin.router)
app.include_router(promo_router.public_router)
client = TestClient(app)


class TestImageRoute:
    @pytest.fixture(autouse=True)
    def images(self, tmp_path, monkeypatch):
        (tmp_path / "recordatorio_cumpleanos_v1.jpg").write_bytes(b"\xff\xd8jpeg")
        (tmp_path / "v7.PNG").write_bytes(b"\x89PNGdata")
        (tmp_path / "notes.txt").write_text("nope")
        monkeypatch.setattr(promo_router, "PROMO_IMAGE_DIR", tmp_path)

    def test_serves_a_template_image_publicly_with_the_right_type(self):
        r = client.get("/promo/recordatorio_cumpleanos_v1.jpg")           # no API key: Meta cannot log in
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.content == b"\xff\xd8jpeg"
        assert client.get("/promo/v7.PNG").headers["content-type"] == "image/png"

    @pytest.mark.parametrize("name", ["missing.jpg", "notes.txt", "..%2Fsecret.jpg", "a%2Fb.jpg", ".jpg", "x.jpg.exe"])
    def test_missing_wrong_type_or_path_tricks_are_404(self, name):
        assert client.get(f"/promo/{name}").status_code == 404


class TestEndpoints:
    def test_cron_send_is_disabled_without_a_secret_and_rejects_a_wrong_one(self, monkeypatch):
        monkeypatch.delenv("CRON_SECRET", raising=False)
        assert client.get("/api/promo/cron/send").status_code == 503
        monkeypatch.setenv("CRON_SECRET", "s3cret")
        assert client.get("/api/promo/cron/send", headers={"Authorization": "Bearer nope"}).status_code == 401

    def test_cron_send_runs_the_job_with_the_right_secret(self, monkeypatch):
        monkeypatch.setenv("CRON_SECRET", "s3cret")
        with patch.object(sender, "run", AsyncMock(return_value={"mode": "dry_run", "sent": 0})) as run:
            r = client.get("/api/promo/cron/send", headers={"Authorization": "Bearer s3cret"})
        assert r.status_code == 200 and r.json()["mode"] == "dry_run"
        run.assert_awaited_once()

    def test_manual_run_and_status_need_the_api_key(self, monkeypatch):
        monkeypatch.setenv("PROMO_API_KEY", "k")
        assert client.post("/api/promo/send/run").status_code == 401
        assert client.get("/api/promo/send/status").status_code == 401
        with patch.object(sender, "run", AsyncMock(return_value={"sent": 0})) as run:
            r = client.post("/api/promo/send/run?dry_run=true&limit=3", headers={"X-API-Key": "k"})
        assert r.status_code == 200
        assert run.await_args.kwargs["dry_run"] is True and run.await_args.kwargs["limit"] == 3
