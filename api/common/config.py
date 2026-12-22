"""Environment-driven configuration shared by the order bot, the board API and the promo bot."""
from __future__ import annotations

import os

from dotenv import load_dotenv

load_dotenv()  # no-op in production (Vercel injects env vars directly)

# ── WhatsApp Cloud API ───────────────────────────────────────────────────────
WA_VERIFY_TOKEN: str = os.getenv("WHATSAPP_VERIFY_TOKEN", "")
WA_TOKEN: str = os.getenv("WHATSAPP_TOKEN", "")
WA_PHONE_ID: str = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
WA_API_VERSION: str = os.getenv("WHATSAPP_API_VERSION", "v21.0")
WA_API_URL = f"https://graph.facebook.com/{WA_API_VERSION}/{WA_PHONE_ID}/messages"

# ── Shopify Admin API ────────────────────────────────────────────────────────
SHOPIFY_DOMAIN: str = os.getenv("SHOPIFY_STORE_DOMAIN", "")
SHOPIFY_VERSION: str = os.getenv("SHOPIFY_API_VERSION", "2025-01")
# New Dev Dashboard apps use client_credentials (expiring tokens).
# Legacy admin-created apps can still set SHOPIFY_ADMIN_TOKEN as a static fallback.
SHOPIFY_CLIENT_ID: str = os.getenv("SHOPIFY_CLIENT_ID", "")
SHOPIFY_CLIENT_SECRET: str = os.getenv("SHOPIFY_CLIENT_SECRET", "")
SHOPIFY_STATIC_TOKEN: str = os.getenv("SHOPIFY_ADMIN_TOKEN", "")
SHOPIFY_GQL_URL = f"https://{SHOPIFY_DOMAIN}/admin/api/{SHOPIFY_VERSION}/graphql.json"
