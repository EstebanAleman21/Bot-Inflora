"""Shopify Admin GraphQL client with Redis-cached client_credentials token."""
from __future__ import annotations

import logging
from typing import Any

import httpx

from .config import (
    SHOPIFY_CLIENT_ID,
    SHOPIFY_CLIENT_SECRET,
    SHOPIFY_DOMAIN,
    SHOPIFY_GQL_URL,
    SHOPIFY_STATIC_TOKEN,
)
from .redis_client import get_redis

log = logging.getLogger(__name__)


async def get_shopify_token() -> str:
    """
    Return a valid Shopify Admin API access token.

    Strategy (in order):
      1. If SHOPIFY_ADMIN_TOKEN is set (legacy static token), use it directly.
      2. Otherwise use SHOPIFY_CLIENT_ID + SHOPIFY_CLIENT_SECRET to request a
         short-lived token via the OAuth2 client_credentials grant. The token
         is cached in Redis under "shopify:token" with a TTL 60s shorter than
         its actual expiry so we refresh it before it goes stale.
    """
    # Static token path (legacy admin-created apps)
    if SHOPIFY_STATIC_TOKEN:
        return SHOPIFY_STATIC_TOKEN

    # Validate required config before attempting a network call
    missing = [
        name for name, val in [
            ("SHOPIFY_STORE_DOMAIN", SHOPIFY_DOMAIN),
            ("SHOPIFY_CLIENT_ID", SHOPIFY_CLIENT_ID),
            ("SHOPIFY_CLIENT_SECRET", SHOPIFY_CLIENT_SECRET),
        ] if not val
    ]
    if missing:
        raise ValueError(f"Missing env vars: {', '.join(missing)}")

    redis = get_redis()

    # Check Redis cache first
    cached = await redis.get("shopify:token")
    if cached:
        return cached

    # Fetch a fresh token via client_credentials
    token_url = f"https://{SHOPIFY_DOMAIN}/admin/oauth/access_token"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            token_url,
            data={
                "client_id": SHOPIFY_CLIENT_ID,
                "client_secret": SHOPIFY_CLIENT_SECRET,
                "grant_type": "client_credentials",
            },
        )
        resp.raise_for_status()
        data = resp.json()

    token: str = data["access_token"]
    # Cache with a 60s safety buffer before actual expiry (default ~24h)
    ttl = int(data.get("expires_in", 86400)) - 60
    await redis.set("shopify:token", token, ex=ttl)
    log.info("Fetched fresh Shopify access token (TTL %ds)", ttl)
    return token


async def shopify_gql(query: str, variables: dict | None = None) -> dict:
    """
    Execute a Shopify Admin GraphQL request and return the parsed response.
    Raises httpx.HTTPStatusError on non-2xx responses.
    """
    token = await get_shopify_token()
    headers = {
        "X-Shopify-Access-Token": token,
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {"query": query}
    if variables:
        payload["variables"] = variables

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(SHOPIFY_GQL_URL, json=payload, headers=headers)
        resp.raise_for_status()
        return resp.json()

