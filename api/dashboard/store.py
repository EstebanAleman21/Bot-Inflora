"""Supabase reads and writes for the dashboard tables."""
from __future__ import annotations

from typing import Any

from ..common.supabase import rest

PAGE = 1000   # PostgREST's default row limit


async def select_all(table: str, params: list[tuple[str, str]], order: str) -> list[dict]:
    out: list[dict] = []
    while True:
        rows = await rest("GET", table, params=params + [("order", order), ("limit", str(PAGE)), ("offset", str(len(out)))])
        out.extend(rows or [])
        if not rows or len(rows) < PAGE:
            return out


async def upsert(table: str, rows: list[dict], on_conflict: str) -> None:
    for i in range(0, len(rows), 500):
        await rest("POST", table, params={"on_conflict": on_conflict}, json=rows[i:i + 500],
                   headers={"Prefer": "resolution=merge-duplicates,return=minimal"})


async def get_state() -> dict[str, str]:
    return {r["key"]: r["value"] for r in await rest("GET", "dashboard_state", params={"select": "key,value"}) or []}


async def set_state(**values: Any) -> None:
    await upsert("dashboard_state", [{"key": k, "value": str(v)} for k, v in values.items()], "key")
