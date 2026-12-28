"""Who is calling? Verifies the Supabase access token and loads the staff profile."""
from __future__ import annotations

import hashlib
import logging
import time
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
