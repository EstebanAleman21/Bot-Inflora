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
