"""Who is calling? Verifies the Supabase access token and loads the staff profile."""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Header, HTTPException

from ..common import supabase

log = logging.getLogger(__name__)

ROLES = ("admin", "manager", "florista", "conductor")

_CACHE_TTL = 30.0   # seconds; also how long a deactivated account keeps working
_CACHE_MAX = 200
_cache: dict[str, tuple[float, "User"]] = {}


@dataclass(frozen=True)
class User:
    id: str
    username: str
    full_name: str
    role: str


def clear_cache() -> None:
    _cache.clear()


async def _resolve(token: str) -> User:
    digest = hashlib.sha256(token.encode()).hexdigest()
    hit = _cache.get(digest)
    if hit and hit[0] > time.monotonic():
        return hit[1]

    resp = await supabase.request("GET", "/auth/v1/user", user_token=token)
    if resp.status_code in (401, 403):
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    if resp.status_code != 200:
        raise supabase.SupabaseError(f"Auth answered {resp.status_code}", resp.status_code)
    uid = resp.json().get("id")
    if not uid:
        raise HTTPException(status_code=401, detail="Invalid or expired session")

    rows = await supabase.rest("GET", "profiles", params={
        "select": "id,username,full_name,role,active", "id": f"eq.{uid}"})
    if not rows or not rows[0]["active"] or rows[0]["role"] not in ROLES:
        raise HTTPException(status_code=403, detail="This account has no access")
    row = rows[0]
    user = User(id=row["id"], username=row["username"], full_name=row["full_name"], role=row["role"])

    if len(_cache) >= _CACHE_MAX:
        _cache.clear()
    _cache[digest] = (time.monotonic() + _CACHE_TTL, user)
    return user


async def current_user(authorization: str | None = Header(default=None)) -> User:
    """Dependency: the signed-in staff member. 401 without a valid session, 403 without a role."""
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="Login required")
    try:
        return await _resolve(token.strip())
    except supabase.SupabaseError as exc:   # fail closed
        log.error("login check failed: %s", exc)
        raise HTTPException(status_code=503, detail="Login service unavailable") from exc


def auth_required() -> bool:
    """The switch: while off, routes behave as they did before staff login existed."""
    return os.getenv("AUTH_REQUIRED", "").strip().lower() in ("on", "true", "1", "yes")


def guard(*roles: str, api_key: Callable[[], str] = lambda: ""):
    """Dependency for a protected route. Returns the signed-in User, or None for API-key / open access.

    AUTH_REQUIRED on:  a session with one of `roles`, or the route's API key if one is configured.
    AUTH_REQUIRED off: the old behaviour (API key checked only if configured); a session, when
                       sent, is still read so changes can be attributed to a person.
    """
    async def dependency(authorization: str | None = Header(default=None),
                         x_api_key: str | None = Header(default=None)) -> User | None:
        key = api_key()
        key_ok = bool(key) and hmac.compare_digest((x_api_key or "").encode(), key.encode())
        if not auth_required():
            if key and not key_ok:
                raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")
            try:
                return await current_user(authorization)
            except HTTPException:
                return None
        if key_ok:
            return None
        user = await current_user(authorization)
        if user.role not in roles:
            raise HTTPException(status_code=403, detail="Your role cannot do this")
        return user

    return dependency
