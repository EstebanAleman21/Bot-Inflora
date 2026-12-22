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
