"""
Consent tracking for promotional messages.

Redis layout
------------
  promo:optin:{phone}   JSON  {"status": "opted_in"|"opted_out", "source": str,
                                "at": ISO-8601, "history": [{"status","source","at"}, ...]}
  promo:optin:index     zset  member = phone, score = last-change unix ts

Phones are stored in the canonical form from normalize_phone() (e.g. 528112345678).  A phone with no record has NOT consented and must not be messaged.
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timezone
from typing import Literal

from ..common.redis_client import get_redis
from .config import PREFIX

Status = Literal["opted_in", "opted_out"]

OPTIN_KEY = PREFIX + "optin:"
OPTIN_INDEX = PREFIX + "optin:index"
_HISTORY_LIMIT = 20

# Whole-message keywords (compared after lowercasing, stripping accents and punctuation).
_OPTOUT_WORDS = frozenset({"stop", "baja", "parar", "unsubscribe", "cancelar suscripcion",
                           "no mas", "dejar de recibir"})
_OPTIN_WORDS = frozenset({"alta", "suscribir", "suscribirme", "start", "quiero promociones"})


def normalize_phone(raw: str) -> str:
    """Canonical key for a phone: digits only, no "+".

    Mexican numbers appear as 10 digits, 52+10, or the legacy 521+10 (WhatsApp used
    "521…" for mobiles). All three collapse to 52+10 so a STOP that arrives as
    521811… still matches a consent stored as 52811…. Other countries: digits as given.
    Returns "" when the input has no digits.
    """
    d = re.sub(r"\D", "", raw or "")
    if len(d) == 10:
        return "52" + d
    if len(d) == 13 and d.startswith("521"):
        return "52" + d[3:]
    return d


def parse_keyword(text: str) -> Literal["optin", "optout"] | None:
    """Classify a WHOLE message as an opt-in / opt-out request, else None."""
    t = unicodedata.normalize("NFD", (text or "").lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    t = re.sub(r"[^\w\s]", "", t).strip()
    t = re.sub(r"\s+", " ", t)
    if t in _OPTOUT_WORDS or t.startswith("dejar de recibir"):   # incl. the template button "Dejar de recibir mensajes"
        return "optout"
    if t in _OPTIN_WORDS:
        return "optin"
    return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def get_record(phone: str) -> dict | None:
    raw = await get_redis().get(OPTIN_KEY + normalize_phone(phone))
    if raw is None:
        return None
    return json.loads(raw) if isinstance(raw, (str, bytes)) else raw


async def get_status(phone: str) -> Status | None:
    rec = await get_record(phone)
    return rec["status"] if rec else None


async def is_sendable(phone: str) -> bool:
    """True only for phones with an explicit, current opt-in."""
    return await get_status(phone) == "opted_in"


async def _set(phone: str, status: Status, source: str) -> dict:
    phone = normalize_phone(phone)
    if not phone:
        raise ValueError("phone has no digits")
    at = _now()
    prev = await get_record(phone)
    history = (prev or {}).get("history", [])
    history.append({"status": status, "source": source, "at": at.isoformat()})
    rec = {"status": status, "source": source, "at": at.isoformat(),
           "history": history[-_HISTORY_LIMIT:]}
    redis = get_redis()
    await redis.set(OPTIN_KEY + phone, json.dumps(rec))
    await redis.zadd(OPTIN_INDEX, {phone: at.timestamp()})
    return rec


async def record_optin(phone: str, source: str) -> dict:
    """source examples: "whatsapp_keyword", "shopify_checkout", "in_store", "import"."""
    return await _set(phone, "opted_in", source)


async def record_optout(phone: str, source: str) -> dict:
    return await _set(phone, "opted_out", source)
