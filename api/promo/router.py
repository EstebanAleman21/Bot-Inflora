"""
Promo bot inbound webhook (separate WhatsApp number from the order bot).

  GET  /api/promo/webhook   Meta verification handshake
  POST /api/promo/webhook   Inbound messages: STOP/BAJA opts out, ALTA opts in.
                            Anything else gets a short help text.
Always returns 200 so Meta does not retry.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from ..common.whatsapp import send_text
from . import delivery, optin, writeback
from ..common.redis_client import get_redis
from .config import (PREFIX, PROMO_WA_API_URL, PROMO_WA_TOKEN, PROMO_WA_VERIFY_TOKEN, free_text_mode,
                     orders_phone, orders_phone_display)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/promo", tags=["promo"])
public_router = APIRouter(tags=["promo-public"])

# Template header images: public/promo/<template name>.jpg, so PROMO_IMAGE_BASE_URL=https://<domain>/promo/ works.
# Vercel serves public/ itself; this route is the fallback if it does not. Meta fetches these without logging in.
PROMO_IMAGE_DIR = Path(__file__).resolve().parents[2] / "public" / "promo"
_IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
_IMAGE_NAME = re.compile(r"^[A-Za-z0-9_-]+\.(jpg|jpeg|png)$", re.IGNORECASE)

MSG_OPTED_OUT = "Listo, ya no recibirás promociones de INFLORA. Escribe *ALTA* si quieres volver a recibirlas."
MSG_OPTED_IN = "¡Gracias! Te enviaremos promociones de INFLORA. Escribe *BAJA* en cualquier momento para dejar de recibirlas."
MSG_HELP = "Escribe *ALTA* para recibir promociones de INFLORA o *BAJA* para dejar de recibirlas."


REDIRECT_KEY = PREFIX + "redirect:"        # {phone}: set for 24 h after the orders-number reply
_OTHER_TYPES = frozenset({"image", "audio", "video", "document", "sticker", "location", "contacts"})


def msg_redirect() -> str:
    return (f"Este número solo envía avisos de INFLORA y no atiende pedidos. 🌸 "
            f"Para pedidos escríbenos al {orders_phone_display()}: https://wa.me/{orders_phone()}")


async def _reply(phone: str, body: str) -> None:
    await send_text(phone, body, url=PROMO_WA_API_URL, token=PROMO_WA_TOKEN)


async def handle_inbound(phone: str, text: str) -> None:
    kind = optin.parse_keyword(text)
    if kind == "optout":
        await writeback.optout_with_writeback(phone, "whatsapp_keyword")
        await _reply(phone, MSG_OPTED_OUT)
    elif kind == "optin":
        await optin.record_optin(phone, "whatsapp_keyword")
        await _reply(phone, MSG_OPTED_IN)
    else:
        await handle_other(phone)


async def handle_other(phone: str) -> None:
    """A message that is not an opt-in/opt-out request (see config.free_text_mode)."""
    mode = free_text_mode()
    if mode == "silent":
        return
    if mode == "help":
        await _reply(phone, MSG_HELP)
        return
    # redirect: once per person per day, so a chatty customer (or another bot) cannot get a stream of replies
    if await get_redis().set(REDIRECT_KEY + optin.normalize_phone(phone), "1", ex=86400, nx=True):
        await _reply(phone, msg_redirect())


@router.get("/webhook")
async def verify(request: Request) -> Response:
    q = request.query_params
    if (q.get("hub.mode") == "subscribe" and PROMO_WA_VERIFY_TOKEN
            and q.get("hub.verify_token") == PROMO_WA_VERIFY_TOKEN):
        return PlainTextResponse(q.get("hub.challenge", ""))
    return Response(status_code=403)


@router.post("/webhook")
async def receive(request: Request) -> JSONResponse:
    try:
        body = await request.json()
        value = body["entry"][0]["changes"][0]["value"]
        if value.get("statuses"):
            await delivery.record(value["statuses"])    # sent / delivered / read / failed (+ why)
        msg = (value.get("messages") or [None])[0]
        if msg and msg.get("type") == "text":
            await handle_inbound(msg.get("from", ""), msg["text"].get("body", ""))
        elif msg and msg.get("type") == "button":
            # Quick-reply button on a TEMPLATE (e.g. "Dejar de recibir") arrives as type "button".
            await handle_inbound(msg.get("from", ""), (msg.get("button") or {}).get("text", ""))
        elif msg and msg.get("type") in _OTHER_TYPES:
            await handle_other(msg.get("from", ""))       # photos, voice notes, etc. (not reactions)
        elif msg and msg.get("type") == "interactive":
            # Button replies (e.g. a "Dejar de recibir" quick-reply on a template).
            reply = msg["interactive"].get("button_reply") or {}
            await handle_inbound(msg.get("from", ""), reply.get("title", ""))
    except Exception:
        log.exception("Unhandled error in promo webhook")
    return JSONResponse({"status": "ok"})


@public_router.get("/promo/{filename}")
async def promo_image(filename: str) -> Response:
    if not _IMAGE_NAME.match(filename):
        return Response(status_code=404)
    path = PROMO_IMAGE_DIR / filename
    if not path.is_file():
        return Response(status_code=404)
    return FileResponse(path, media_type=_IMAGE_TYPES[path.suffix.lower()],
                        headers={"Cache-Control": "public, max-age=3600"})
