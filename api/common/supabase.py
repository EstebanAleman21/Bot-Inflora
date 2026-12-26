"""Minimal Supabase HTTP client (Auth + PostgREST). The secret key never leaves the backend."""
from __future__ import annotations

import os
from typing import Any

import httpx


class SupabaseError(RuntimeError):
    """Supabase is not configured, unreachable, or returned an unexpected answer."""

    def __init__(self, message: str, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code   # PostgREST / Postgres error code, e.g. "23505" (unique violation)


_transport: httpx.AsyncBaseTransport | None = None   # tests swap in a mock transport


def configured() -> bool:
    return bool(os.getenv("SUPABASE_URL") and os.getenv("SUPABASE_SECRET_KEY"))


async def request(method: str, path: str, *, user_token: str | None = None,
                  params: Any = None, json: Any = None,
                  headers: dict[str, str] | None = None) -> httpx.Response:
    """Call Supabase. With user_token the call is made on behalf of that user (Auth endpoints);
    otherwise with the secret key's full access."""
    if not configured():
        raise SupabaseError("Set SUPABASE_URL and SUPABASE_SECRET_KEY")
    key = os.environ["SUPABASE_SECRET_KEY"]
    sent = {"apikey": key, **(headers or {})}
    if user_token:
        sent["Authorization"] = f"Bearer {user_token}"
    elif not key.startswith("sb_"):   # legacy service_role keys are JWTs and go in both headers
        sent["Authorization"] = f"Bearer {key}"
    try:
        async with httpx.AsyncClient(timeout=10, transport=_transport) as client:
            return await client.request(method, os.environ["SUPABASE_URL"].rstrip("/") + path,
                                        params=params, json=json, headers=sent)
    except httpx.HTTPError as exc:
        raise SupabaseError(f"Supabase unreachable: {type(exc).__name__}") from exc


async def rest(method: str, table: str, **kwargs: Any) -> Any:
    """PostgREST call that returns the decoded body and raises SupabaseError on failure."""
    resp = await request(method, f"/rest/v1/{table}", **kwargs)
    if resp.status_code >= 400:
        try:
            body = resp.json()
        except ValueError:
            body = {}
        raise SupabaseError(body.get("message") or f"Supabase answered {resp.status_code}",
                            resp.status_code, body.get("code"))
    return resp.json() if resp.content else None
