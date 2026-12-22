"""Shared async Upstash Redis client (singleton, lazily initialised)."""
from __future__ import annotations

import os

from upstash_redis.asyncio import Redis

_redis: Redis | None = None


def get_redis() -> Redis:
    """Return the shared async Redis client, creating it on first call.

    Vercel's Upstash Storage integration injects KV-prefixed variable names;
    we read those explicitly and fall back to the plain names for local dev.
    """
    global _redis
    if _redis is None:
        url = (
            os.getenv("UPSTASH_REDIS_BACKUP_URL")              # new backup database
            or os.getenv("UPSTASH_REDIS_REST_KV_REST_API_URL") # Vercel Storage integration
            or os.getenv("UPSTASH_REDIS_REST_URL", "")         # local dev fallback
        )
        token = (
            os.getenv("UPSTASH_REDIS_BACKUP_TOKEN")
            or os.getenv("UPSTASH_REDIS_REST_KV_REST_API_TOKEN")
            or os.getenv("UPSTASH_REDIS_REST_TOKEN", "")
        )
        _redis = Redis(url=url, token=token)
    return _redis
