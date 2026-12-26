"""Login verification and GET /me."""
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.auth.router import router
from api.common import supabase

app = FastAPI()
app.include_router(router)
client = TestClient(app)


def test_me_returns_profile(fake_supabase):
    resp = client.get("/me", headers=fake_supabase.add_user("manager", username="ana"))
    assert resp.status_code == 200
    assert resp.json() == {"id": "uid-ana", "username": "ana", "full_name": "Ana", "role": "manager"}


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer "}, {"Authorization": "token-x"},
                                     {"Authorization": "Bearer nope"}])
def test_me_needs_a_valid_session(fake_supabase, headers):
    assert client.get("/me", headers=headers).status_code == 401


def test_inactive_or_missing_profile_is_refused(fake_supabase):
    assert client.get("/me", headers=fake_supabase.add_user("admin", active=False)).status_code == 403
    fake_supabase.tokens["token-ghost"] = "uid-ghost"
    assert client.get("/me", headers={"Authorization": "Bearer token-ghost"}).status_code == 403


def test_secret_key_is_not_sent_as_a_bearer_token(fake_supabase):
    client.get("/me", headers=fake_supabase.add_user("admin"))
    auth_call, profile_call = fake_supabase.requests
    assert auth_call.headers["Authorization"] == "Bearer token-admin"
    assert profile_call.headers["apikey"] == "sb_secret_test"
    assert "Authorization" not in profile_call.headers


def test_fails_closed_when_supabase_is_down(fake_supabase, monkeypatch):
    def boom(request):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(supabase, "_transport", httpx.MockTransport(boom))
    assert client.get("/me", headers={"Authorization": "Bearer t"}).status_code == 503


def test_fails_closed_when_unconfigured(monkeypatch):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    assert client.get("/me", headers={"Authorization": "Bearer t"}).status_code == 503
