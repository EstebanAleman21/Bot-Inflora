"""WhatsApp Cloud API helpers (send text / buttons / list / image, read receipts)."""
from __future__ import annotations

from typing import Any

import httpx

from .config import WA_API_URL, WA_TOKEN


async def _wa_post(payload: dict, *, url: str | None = None, token: str | None = None) -> dict:
    """
    POST a payload to the WhatsApp Cloud API messages endpoint.
    Returns the parsed JSON response (or raises on HTTP errors).
    """
    headers = {
        "Authorization": f"Bearer {token or WA_TOKEN}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(url or WA_API_URL, json=payload, headers=headers)
        resp.raise_for_status()
        return resp.json()


async def send_text(to: str, body: str, *, url: str | None = None, token: str | None = None) -> None:
    """Send a plain-text WhatsApp message to *to* (international phone number)."""
    await _wa_post({
        "messaging_product": "whatsapp",
        "to": to,
        "type": "text",
        "text": {"body": body},
    }, url=url, token=token)


async def send_template(to: str, name: str, language: str, body_params: list[str] | None = None,
                        *, header_image_url: str | None = None,
                        url: str | None = None, token: str | None = None) -> dict:
    """Send an approved message template. body_params fill {{1}}, {{2}}... in order.

    header_image_url: public https link to the image, for templates created with an IMAGE header
    (Meta rejects the send with error 132012 if the template has an image header and none is given).
    Returns Meta's response.
    """
    template: dict = {"name": name, "language": {"code": language}}
    components: list[dict] = []
    if header_image_url:
        components.append({"type": "header", "parameters": [{"type": "image", "image": {"link": header_image_url}}]})
    if body_params:
        components.append({"type": "body", "parameters": [{"type": "text", "text": p} for p in body_params]})
    if components:
        template["components"] = components
    return await _wa_post({
        "messaging_product": "whatsapp",
        "to": to,
        "type": "template",
        "template": template,
    }, url=url, token=token)


async def send_buttons(to: str, body: str, buttons: list[dict]) -> None:
    """
    Send an interactive reply-buttons message.

    Meta limits:
      - Maximum 3 buttons per message.
      - Button title max 20 characters (enforced by truncation).
      - Each button id must be unique.

    Each button dict: {"id": str, "title": str}
    """
    # Enforce Meta limits
    buttons = buttons[:3]
    safe_buttons = [
        {
            "type": "reply",
            "reply": {
                "id": btn["id"],
                "title": btn["title"][:20],
            },
        }
        for btn in buttons
    ]

    await _wa_post({
        "messaging_product": "whatsapp",
        "to": to,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body},
            "action": {"buttons": safe_buttons},
        },
    })


async def mark_as_read(message_id: str) -> None:
    """
    Mark an incoming message as read and trigger the typing animation in one request.
    Sends blue double ticks + typing indicator on the sender's side.
    WhatsApp auto-dismisses the typing indicator when the reply is sent (or after 25s).
    Fails silently — never blocks message processing.
    """
    try:
        await _wa_post({
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
            "typing_indicator": {"type": "text"},
        })
    except Exception:
        pass  # non-critical


async def send_image(to: str, url: str, caption: str = "") -> None:
    """Send an image message via URL. The URL must be publicly accessible HTTPS."""
    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "image",
        "image": {"link": url},
    }
    if caption:
        payload["image"]["caption"] = caption
    await _wa_post(payload)


async def send_list(
    to: str,
    body: str,
    button_text: str,
    section_title: str,
    rows: list[dict],
) -> None:
    """
    Send an interactive list message.

    Meta limits:
      - Maximum 10 rows total.
      - Row title max 24 characters.
      - Row description max 72 characters.

    Each row dict: {"id": str, "title": str, "description": str}

    The description is a good place to put the full product name + price so
    that truncated 24-char titles remain informative to staff.
    """
    rows = rows[:10]
    safe_rows = [
        {
            "id": row["id"],
            "title": row["title"][:24],
            "description": row.get("description", "")[:72],
        }
        for row in rows
    ]

    await _wa_post({
        "messaging_product": "whatsapp",
        "to": to,
        "type": "interactive",
        "interactive": {
            "type": "list",
            "body": {"text": body},
            "action": {
                "button": button_text[:20],
                "sections": [
                    {"title": section_title[:24], "rows": safe_rows}
                ],
            },
        },
    })
