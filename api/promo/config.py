"""Promo-bot configuration. Uses a SEPARATE WhatsApp number from the order bot."""
from __future__ import annotations

import os

PROMO_WA_TOKEN: str = os.getenv("PROMO_WHATSAPP_TOKEN") or os.getenv("WHATSAPP_TOKEN", "")
PROMO_WA_PHONE_ID: str = os.getenv("PROMO_WHATSAPP_PHONE_NUMBER_ID", "")
PROMO_WA_VERIFY_TOKEN: str = os.getenv("PROMO_WHATSAPP_VERIFY_TOKEN", "")
PROMO_WA_API_VERSION: str = os.getenv("WHATSAPP_API_VERSION", "v21.0")
PROMO_WA_API_URL = (
    f"https://graph.facebook.com/{PROMO_WA_API_VERSION}/{PROMO_WA_PHONE_ID}/messages"
)

# Redis key prefix — keeps promo data apart from orders ("board:", "session:", "shopify:").
PREFIX = "promo:"

# Who may be messaged when there is NO explicit consent event for them:
#   "opt_out" (default): anyone with a phone number, until they send BAJA / are unsubscribed.
#   "opt_in"           : only people with an explicit opt-in (Shopify SUBSCRIBED, ALTA, in-store, import).
# Read at call time so it can be switched with an env var + redeploy.
def consent_mode() -> str:
    mode = os.getenv("PROMO_CONSENT_MODE", "opt_out").strip().lower()
    return mode if mode in ("opt_in", "opt_out") else "opt_out"


# What the bot does with a customer's message that is not BAJA/ALTA/the opt-out button:
#   "redirect" (default): one short reply (at most once a day per person) pointing to the orders number
#   "silent"            : no reply
#   "help"              : the old "Escribe ALTA / BAJA" text, every time
# BAJA/STOP words and the template's opt-out button are always honoured, whatever this is set to.
def free_text_mode() -> str:
    mode = os.getenv("PROMO_FREE_TEXT_REPLY", "redirect").strip().lower()
    return mode if mode in ("redirect", "silent", "help") else "redirect"


def orders_phone() -> str:
    """Public number where customers can place orders (digits with country code, no +)."""
    return "".join(c for c in os.getenv("PROMO_ORDERS_PHONE", "528133877444") if c.isdigit())


def orders_phone_display() -> str:
    p = orders_phone()
    return f"+52 {p[2:4]} {p[4:8]} {p[8:]}" if p.startswith("52") and len(p) == 12 else f"+{p}"
