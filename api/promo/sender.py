"""
Promo send job: sends the stored "scheduled" reminders as WhatsApp marketing templates.

One pipeline for testing and for real. Only the RECIPIENT differs:

  PROMO_SENDING_ENABLED=on                 LIVE   each reminder goes to its real buyer
  (off/unset) + PROMO_TEST_PHONES=a,b,c    TEST   the SAME reminders, template choice, consent re-check, cap and
                                                  logging, but they go to your test numbers: one promo per test
                                                  number (the 1st reminder to the 1st number, and so on). Reminders
                                                  stay "scheduled" so nothing is consumed before go-live.
  (off/unset) and no test numbers          DRY    nothing is sent; run() only reports what it would send

Going live is flipping PROMO_SENDING_ENABLED to "on"; nothing else changes.

Every reminder is re-checked for BAJA/opt-out right before sending (fails closed: if the check errors, no send).
A claim key stops two overlapping runs from sending the same reminder twice.

Templates, per occasion (Meta template names, comma-separated, rotated by order number so retries use the same one):
  PROMO_TEMPLATES_CUMPLEANOS=cumple_1,cumple_2        PROMO_TEMPLATES_ANIVERSARIO=aniv_1,aniv_2
  Each template gets the buyer's first name as {{1}}. Append ":novar" for a template with no variable (cumple_6:novar).
  Templates with an IMAGE header need a public https image link. Looked up in this order, first one set wins:
    PROMO_IMAGE_<TEMPLATE NAME IN CAPITALS>   an explicit link for one template (override)
    PROMO_IMAGE_BASE_URL                       base link + template name + extension, e.g.
                                               https://bot-inflora.vercel.app/promo/ -> .../promo/<template>.jpg
                                               (extension from PROMO_IMAGE_EXT, default jpg)
    PROMO_HEADER_IMAGE_CUMPLEANOS / _ANIVERSARIO   one image per occasion
    PROMO_HEADER_IMAGE_URL                     one image for everything
  Append ":noimg" to a template name that has no image header.
  PROMO_TEMPLATE_LANG (default es_MX), PROMO_DAILY_CAP (default 50), PROMO_MAX_LATE_DAYS (default 2).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import date, datetime, timezone
from typing import Any, NamedTuple

import httpx

from ..common.redis_client import get_redis
from ..common.whatsapp import send_template
from . import consent, optin, schedule
from .config import PREFIX, PROMO_WA_API_URL, PROMO_WA_TOKEN

log = logging.getLogger(__name__)

CLAIM = PREFIX + "send:claim:"      # {order}: set (NX) while/after a LIVE send, so it can never go out twice
TESTED = PREFIX + "send:tested:"    # {order}: this reminder already went to the test numbers
COUNT = PREFIX + "send:count:"      # {mode}:{date}: messages sent today
LOG = PREFIX + "send:log:"          # {date}: JSON lines, one per send attempt (phones masked to last 4 digits)
MAX_ATTEMPTS = 3
OCCASIONS = ("cumpleanos", "aniversario")


# ---- configuration (read at call time so an env change + redeploy is all it takes) ----------

def live_enabled() -> bool:
    return os.getenv("PROMO_SENDING_ENABLED", "").strip().lower() in ("on", "true", "1", "yes")


def test_phones() -> tuple[list[str], int]:
    """(valid canonical numbers in the order given, count of unusable entries)."""
    out: list[str] = []
    bad = 0
    for part in re.split(r"[,;\n]+", os.getenv("PROMO_TEST_PHONES", "")):    # spaces inside a number are fine
        if not part.strip():
            continue
        p = optin.normalize_phone(part)
        if len(p) < 11:
            bad += 1
        elif p not in out:
            out.append(p)
    return out, bad


def current_mode() -> str:
    if live_enabled():
        return "live"
    return "test" if test_phones()[0] else "dry_run"


def _int_env(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, "").strip() or default))
    except ValueError:
        return default


def daily_cap() -> int:
    return _int_env("PROMO_DAILY_CAP", 50)


def max_late_days() -> int:
    return _int_env("PROMO_MAX_LATE_DAYS", 2)


def language() -> str:
    return os.getenv("PROMO_TEMPLATE_LANG", "").strip() or "es_MX"


class Tpl(NamedTuple):
    name: str
    takes_name: bool     # the buyer's first name fills {{1}}
    image: bool          # send the header image (when a link is configured)


def _https(url: str) -> str | None:
    url = (url or "").strip()
    return url if url.lower().startswith("https://") else None


def header_image_url(occasion: str, template: str | None = None) -> str | None:
    """The image link for a template: explicit variable, base link + name, its occasion's, else the shared one."""
    if template:
        found = _https(os.getenv("PROMO_IMAGE_" + re.sub(r"\W", "_", template).upper(), ""))
        if found:
            return found
        base = _https(os.getenv("PROMO_IMAGE_BASE_URL", ""))
        if base:
            ext = os.getenv("PROMO_IMAGE_EXT", "").strip().lstrip(".").lower() or "jpg"
            return f"{base.rstrip('/')}/{template}.{ext}"
    return _https(os.getenv(f"PROMO_HEADER_IMAGE_{occasion.upper()}", "")) \
        or _https(os.getenv("PROMO_HEADER_IMAGE_URL", ""))


def templates_for(occasion: str) -> list[Tpl]:
    """Templates configured for the occasion. Flags after the name: ":novar", ":noimg" (any order)."""
    out: list[Tpl] = []
    for part in os.getenv(f"PROMO_TEMPLATES_{occasion.upper()}", "").split(","):
        name, *flags = [x.strip() for x in part.split(":")]
        if not name:
            continue
        flags = {f.lower() for f in flags}
        out.append(Tpl(name, "novar" not in flags, "noimg" not in flags))
    return out


def choose_template(order: str, occasion: str) -> Tpl | None:
    """Stable pick (same order -> same template on every retry and in test and live)."""
    options = templates_for(occasion)
    if not options:
        return None
    h = int(hashlib.sha1(schedule._digits(order).encode()).hexdigest(), 16)
    return options[h % len(options)]


# ---- helpers --------------------------------------------------------------------------------

def _l4(phone: str | None) -> str | None:
    return phone[-4:] if phone else None


async def _sent_today(redis, mode: str, today: date) -> int:
    return int(await redis.get(f"{COUNT}{mode}:{today.isoformat()}") or 0)


async def _bump(redis, mode: str, today: date) -> None:
    key = f"{COUNT}{mode}:{today.isoformat()}"
    await redis.incr(key)
    await redis.expire(key, 3 * 86400)


async def _log(redis, today: date, row: dict) -> None:
    key = LOG + today.isoformat()
    await redis.rpush(key, json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **row}))
    await redis.expire(key, 90 * 86400)


def _error_text(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}: {exc.response.text[:300]}"
    return f"{type(exc).__name__}: {exc}"[:300]


# ---- the job ---------------------------------------------------------------------------------

async def run(*, dry_run: bool = False, include_upcoming: bool | None = None, limit: int | None = None,
              repeat_test: bool = False, today: date | None = None) -> dict[str, Any]:
    """Send what is due. dry_run=True never sends or changes anything, in any mode.

    include_upcoming: also take reminders whose send date is still ahead. Default: yes in test mode (so you can
    test on any day), no when live.  repeat_test: let a reminder go to the test numbers again.
    """
    today = today or schedule.local_today()
    redis = get_redis()
    mode = current_mode()
    live = mode == "live"
    testers, _ = test_phones()
    if include_upcoming is None:
        include_upcoming = not live
    cap = daily_cap()
    budget = cap - await _sent_today(redis, mode, today)
    if mode == "test":
        budget = min(budget, len(testers))      # one promo per test number
    if limit is not None:
        budget = min(budget, limit)
    budget = max(budget, 0)

    skipped: dict[str, int] = {}

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    results: list[dict] = []
    for order in await redis.zrange(schedule.INDEX, 0, -1):
        if len(results) >= budget:
            break
        raw = await redis.get(schedule.ENTRY + order)
        if not raw:
            continue
        e = json.loads(raw)
        if e.get("status") != "scheduled":
            continue
        sd = date.fromisoformat(e["send_date"])
        if sd > today and not include_upcoming:
            break                                    # index is sorted by send date: nothing later is due either
        if (today - sd).days > max_late_days():
            skip("too_late")
            if live and not dry_run:
                e["status"] = "missed"
                await redis.set(schedule.ENTRY + order, json.dumps(e))
            continue
        if mode == "test" and not repeat_test and await redis.get(TESTED + order):
            skip("already_sent_to_test_numbers")
            continue
        tpl = choose_template(order, e["occasion"])
        if tpl is None:
            skip("no_template_configured")
            continue
        try:
            verdict = await consent.check(phone=e["phone"])
        except Exception:
            log.exception("consent re-check failed for order %s", order)
            skip("consent_check_failed")             # fail closed
            continue
        if not verdict.get("sendable"):
            skip("opted_out")
            if live and not dry_run:
                e["status"] = "skipped_optout"
                await redis.set(schedule.ENTRY + order, json.dumps(e))
            continue

        name = tpl.name
        target = e["phone"] if mode != "test" else testers[len(results)]
        row = {"order": e["order"], "occasion": e["occasion"], "template": name,
               "to_last4": _l4(target), "mode": mode}
        if dry_run or mode == "dry_run":
            results.append({**row, "status": "would_send"})
            continue
        if live and not await redis.set(CLAIM + order, "1", ex=14 * 86400, nx=True):
            skip("already_claimed")
            continue
        try:
            resp = await send_template(target, name, language(), [e["first_name"]] if tpl.takes_name else None,
                                       header_image_url=header_image_url(e["occasion"], tpl.name) if tpl.image else None,
                                       url=PROMO_WA_API_URL, token=PROMO_WA_TOKEN)
            wamid = ((resp or {}).get("messages") or [{}])[0].get("id")
        except Exception as exc:
            err = _error_text(exc)
            log.warning("promo send failed for %s: %s", e["order"], err)
            if live:
                await redis.delete(CLAIM + order)    # allow a retry on the next run
                e["attempts"] = e.get("attempts", 0) + 1
                e["last_error"] = err
                if e["attempts"] >= MAX_ATTEMPTS:
                    e["status"] = "failed"
                await redis.set(schedule.ENTRY + order, json.dumps(e))
            results.append({**row, "status": "failed", "error": err})
            await _log(redis, today, {**row, "ok": False, "error": err})
            continue
        if live:
            e.update(status="sent", sent_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     template=name, wamid=wamid)
            await redis.set(schedule.ENTRY + order, json.dumps(e))
        else:
            await redis.set(TESTED + order, "1", ex=90 * 86400)
        await _bump(redis, mode, today)
        results.append({**row, "status": "sent", "wamid": wamid})
        await _log(redis, today, {**row, "ok": True, "wamid": wamid})

    return {"mode": mode, "dry_run": dry_run or mode == "dry_run", "today": today.isoformat(),
            "include_upcoming": include_upcoming, "daily_cap": cap, "budget": budget,
            "sent": sum(r["status"] == "sent" for r in results),
            "failed": sum(r["status"] == "failed" for r in results),
            "would_send": sum(r["status"] == "would_send" for r in results),
            "skipped": skipped, "results": results}


async def status(today: date | None = None) -> dict[str, Any]:
    """What a run would do right now, and what is still missing. Never reveals full phone numbers."""
    today = today or schedule.local_today()
    redis = get_redis()
    mode = current_mode()
    testers, bad = test_phones()
    warnings: list[str] = []
    tpls = {o: [t.name + ("" if t.takes_name else ":novar") + ("" if t.image else ":noimg")
                for t in templates_for(o)] for o in OCCASIONS}
    for o, names in tpls.items():
        if not names:
            warnings.append(f"no templates configured for {o} (PROMO_TEMPLATES_{o.upper()})")
        for t in templates_for(o):
            if t.image and not header_image_url(o, t.name):
                warnings.append(f"no https header image for template {t.name} (set PROMO_IMAGE_"
                                f"{re.sub(r'\\W', '_', t.name).upper()} or PROMO_IMAGE_BASE_URL): Meta rejects a template with an image "
                                f"header that is sent without one; add :noimg if it has none")
    if bad:
        warnings.append(f"{bad} entr{'y' if bad == 1 else 'ies'} in PROMO_TEST_PHONES unusable (need country code + number)")
    if mode == "dry_run":
        warnings.append("no live flag and no test numbers: nothing will be sent")
    if live_enabled() and testers:
        warnings.append("PROMO_TEST_PHONES is ignored while PROMO_SENDING_ENABLED is on")
    return {"mode": mode, "live": live_enabled(), "test_phones_last4": [_l4(p) for p in testers],
            "daily_cap": daily_cap(), "sent_today": await _sent_today(redis, mode, today),
            "max_late_days": max_late_days(), "language": language(), "templates": tpls,
            "header_image_set": {t.name: bool(header_image_url(o, t.name)) for o in OCCASIONS for t in templates_for(o) if t.image},
            "warnings": warnings}


async def read_log(day: date | None = None) -> list[dict]:
    day = day or schedule.local_today()
    rows = await get_redis().lrange(LOG + day.isoformat(), 0, -1)
    return [json.loads(r) if isinstance(r, (str, bytes)) else r for r in rows or []]
