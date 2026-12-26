"""GET /me: the signed-in user's name and role, used by the web app to pick a screen."""
from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Depends

from .deps import User, current_user

router = APIRouter(tags=["auth"])


@router.get("/me")
async def me(user: User = Depends(current_user)) -> dict:
    return asdict(user)
