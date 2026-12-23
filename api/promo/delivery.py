"""
Delivery statuses for promo messages.

Meta accepts a send (HTTP 200 + message id) before it tries to deliver. Whether the message actually
arrived comes later, as a "status" event on the webhook: sent / delivered / read / failed, with an error
code when it failed (e.g. 131042 payment problem, 131049 marketing limit for that user, 131053 media
download failed). This module stores those so you can see why a message did not arrive.

  promo:status:log:{date}   JSON lines (phones masked to the last 4 digits), kept 30 days
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone

from ..common.redis_client import get_redis
from . import schedule, sender
from .config import PREFIX

log = logging.getLogger(__name__)
STATUS_LOG = PREFIX + "status:log:"


def _row(st: dict) -> dict:
    errors = [{"code": x.get("code"), "title": x.get("title"),
               "detail": ((x.get("error_data") or {}).get("details") or x.get("message") or "")[:300]}
              for x in st.get("errors") or []]
    rid = str(st.get("recipient_id") or "")
    return {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "id": st.get("id"),
            "status": st.get("status"), "to_last4": rid[-4:] or None,
            "category": (st.get("pricing") or {}).get("category"), "errors": errors}


async def record(statuses: list[dict]) -> None:
    redis = get_redis()
    key = STATUS_LOG + schedule.local_today().isoformat()
    for st in statuses:
        row = _row(st)
        if row["status"] == "failed":
            log.warning("promo message %s failed: %s", row["id"], row["errors"])
        await redis.rpush(key, json.dumps(row))
    if statuses:
        await redis.expire(key, 30 * 86400)


async def read(day: date | None = None, only_failed: bool = False) -> list[dict]:
    """Status rows for a day, each joined to the order it belonged to (via the send log's message id)."""
    day = day or schedule.local_today()
    redis = get_redis()
    rows = [json.loads(r) if isinstance(r, (str, bytes)) else r
            for r in await redis.lrange(STATUS_LOG + day.isoformat(), 0, -1) or []]
    sends = {}
    for d in {day, day.fromordinal(day.toordinal() - 1)}:
        for s in await sender.read_log(d):
            if s.get("wamid"):
                sends[s["wamid"]] = {"order": s.get("order"), "template": s.get("template"), "mode": s.get("mode")}
    for r in rows:
        r.update(sends.get(r["id"], {}))
    return [r for r in rows if r["status"] == "failed"] if only_failed else rows
