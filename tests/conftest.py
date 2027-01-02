"""Shared fake Supabase (Auth + PostgREST) for tests. No network."""
from __future__ import annotations

import httpx
import pytest

from api.auth import deps
from api.common import supabase


class FakeSupabase:
    def __init__(self) -> None:
        self.tokens: dict[str, str] = {}        # access token -> user id
        self.profiles: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []

    def add_user(self, role: str, *, username: str | None = None, active: bool = True) -> dict:
        """Returns the Authorization header for the new user."""
        name = username or role
        uid = f"uid-{name}"
        self.tokens[f"token-{name}"] = uid
        self.profiles[uid] = {"id": uid, "username": name, "full_name": name.title(),
                              "role": role, "active": active}
        return {"Authorization": f"Bearer token-{name}"}

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/auth/v1/user":
            uid = self.tokens.get(request.headers.get("Authorization", "").removeprefix("Bearer "))
            return httpx.Response(200, json={"id": uid}) if uid else httpx.Response(401, json={})
        if path == "/rest/v1/profiles":
            uid = request.url.params["id"].removeprefix("eq.")
            return httpx.Response(200, json=[self.profiles[uid]] if uid in self.profiles else [])
        return httpx.Response(404, json={"message": f"unexpected {path}"})


@pytest.fixture
def fake_supabase(monkeypatch):
    fake = FakeSupabase()
    monkeypatch.setenv("SUPABASE_URL", "https://fake.supabase.test")
    monkeypatch.setenv("SUPABASE_SECRET_KEY", "sb_secret_test")
    monkeypatch.setattr(supabase, "_transport", httpx.MockTransport(fake.handle))
    deps.clear_cache()
    yield fake
    deps.clear_cache()


@pytest.fixture(autouse=True)
def _no_order_lock(request, monkeypatch):
    """Tests that stub order load/save have no Redis to lock in. Those with a `redis` fixture keep the real lock."""
    if "redis" in request.fixturenames:
        return
    from contextlib import nullcontext

    from api import orders

    monkeypatch.setattr(orders, "_order_lock", lambda gid: nullcontext())
