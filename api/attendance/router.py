"""
Attendance API. Always needs a login (it is new, so AUTH_REQUIRED does not apply).

  florista, conductor, admin
    GET   /attendance/stores       Locations for the dropdown
  florista, conductor
    GET   /attendance/me           Open shift (or null) and recent records
    POST  /attendance/check-in     {lat, lng, accuracy_m, store_id}: all may be null (location denied)
    POST  /attendance/check-out    same body
  admin
    GET   /attendance              ?from=YYYY-MM-DD&to=YYYY-MM-DD&user_id=   (Monterrey dates)
    GET   /attendance/export.csv   same filters
    PATCH /attendance/{id}         {check_in_at, check_out_at, reason}
    GET   /attendance/{id}/edits   correction history
"""
from __future__ import annotations

import csv
import io
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import AwareDatetime, BaseModel, Field, model_validator

from ..auth.deps import User, current_user
from ..common import supabase
from .location import locate

log = logging.getLogger(__name__)

TZ = ZoneInfo("America/Monterrey")
_SELECT = "*,profiles!user_id(username,full_name,role),attendance_edits(id)"
_PAGE = 1000           # PostgREST's default row limit
_MAX_RANGE_DAYS = 366


def _need(*roles: str):
    async def dependency(user: User = Depends(current_user)) -> User:
        if user.role not in roles:
            raise HTTPException(status_code=403, detail="Your role cannot do this")
        return user
    return dependency


staff = _need("florista", "conductor")
admin = _need("admin")


class Position(BaseModel):
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    accuracy_m: float | None = Field(default=None, ge=0)
    store_id: int | None = None   # the location the person picked; None = nearest

    @model_validator(mode="after")
    def both_or_neither(self):
        if (self.lat is None) != (self.lng is None):
            raise ValueError("lat and lng go together")
        return self


class Correction(BaseModel):
    check_in_at: AwareDatetime
    check_out_at: AwareDatetime | None   # required; null = the shift is still open
    reason: str = Field(min_length=1, max_length=500, pattern=r"\S")

    @model_validator(mode="after")
    def in_order(self):
        latest = datetime.now(timezone.utc) + timedelta(minutes=5)
        if self.check_in_at > latest or (self.check_out_at and self.check_out_at > latest):
            raise ValueError("Times cannot be in the future")
        if self.check_out_at and self.check_out_at < self.check_in_at:
            raise ValueError("Check-out is before check-in")
        return self


router = APIRouter(prefix="/attendance", tags=["attendance"])


async def _db(method: str, table: str, **kwargs: Any) -> Any:
    try:
        return await supabase.rest(method, table, **kwargs)
    except supabase.SupabaseError as exc:
        if exc.code == "23505":   # attendance_one_open
            raise HTTPException(status_code=409, detail="There is already an open shift") from exc
        log.error("attendance: %s", exc)
        raise HTTPException(status_code=503, detail="Attendance service unavailable") from exc


def _public(row: dict) -> dict:
    """Flatten the embedded profile and edit list."""
    profile = row.pop("profiles", None) or {}
    edits = row.pop("attendance_edits", None) or []
    return {**row, "username": profile.get("username"), "full_name": profile.get("full_name"),
            "role": profile.get("role"), "edited": bool(edits)}


async def _stores() -> list[dict]:
    return await _db("GET", "stores", params={"select": "id,name,lat,lng,radius_m", "active": "is.true", "order": "name"})


async def _stamp(prefix: str, pos: Position) -> dict:
    """Server time plus the position and what it means, as check_in_* / check_out_* columns."""
    stores = await _stores()
    if pos.store_id is not None:   # measure against the picked location only
        stores = [s for s in stores if s["id"] == pos.store_id]
        if not stores:
            raise HTTPException(status_code=422, detail="Unknown location")
    found = locate(pos.lat, pos.lng, pos.accuracy_m, stores)
    if pos.store_id is not None:
        found["store"] = stores[0]["name"]   # kept even without a position
    return {f"{prefix}_at": datetime.now(timezone.utc).isoformat(), f"{prefix}_lat": pos.lat,
            f"{prefix}_lng": pos.lng, f"{prefix}_accuracy_m": pos.accuracy_m,
            f"{prefix}_distance_m": found["distance_m"], f"{prefix}_store": found["store"],
            f"{prefix}_flags": found["flags"]}


@router.get("/stores")
async def list_stores(_: User = Depends(_need("florista", "conductor", "admin"))) -> list[dict]:
    return await _stores()


@router.get("/me")
async def my_attendance(user: User = Depends(staff)) -> dict:
    mine = {"select": _SELECT, "user_id": f"eq.{user.id}"}
    opened = await _db("GET", "attendance", params={**mine, "check_out_at": "is.null"})
    recent = await _db("GET", "attendance", params={**mine, "order": "check_in_at.desc", "limit": 10})
    return {"open": _public(opened[0]) if opened else None, "recent": [_public(r) for r in recent]}


@router.post("/check-in", status_code=201)
async def check_in(pos: Position, user: User = Depends(staff)) -> dict:
    row = {"user_id": user.id, **await _stamp("check_in", pos)}
    saved = await _db("POST", "attendance", params={"select": _SELECT}, json=row,
                      headers={"Prefer": "return=representation"})
    return _public(saved[0])


@router.post("/check-out")
async def check_out(pos: Position, user: User = Depends(staff)) -> dict:
    saved = await _db("PATCH", "attendance",
                      params={"select": _SELECT, "user_id": f"eq.{user.id}", "check_out_at": "is.null"},
                      json=await _stamp("check_out", pos), headers={"Prefer": "return=representation"})
    if not saved:
        raise HTTPException(status_code=409, detail="There is no open shift")
    return _public(saved[0])


async def _search(start: date | None, end: date | None, user_id: UUID | None) -> list[dict]:
    end = end or datetime.now(TZ).date()
    start = start or end - timedelta(days=6)
    if not 0 <= (end - start).days <= _MAX_RANGE_DAYS:
        raise HTTPException(status_code=422, detail="Invalid date range (at most one year)")
    since = datetime.combine(start, time.min, TZ).isoformat()
    until = datetime.combine(end + timedelta(days=1), time.min, TZ).isoformat()
    params: list[tuple[str, Any]] = [("select", _SELECT), ("check_in_at", f"gte.{since}"),
                                     ("check_in_at", f"lt.{until}"), ("order", "check_in_at.desc,id")]
    if user_id:
        params.append(("user_id", f"eq.{user_id}"))
    rows: list[dict] = []
    while True:
        page = await _db("GET", "attendance", params=params + [("limit", _PAGE), ("offset", len(rows))])
        rows += page
        if len(page) < _PAGE:
            return [_public(r) for r in rows]


@router.get("")
async def list_attendance(start: date | None = Query(None, alias="from"), end: date | None = Query(None, alias="to"),
                          user_id: UUID | None = None, _: User = Depends(admin)) -> list[dict]:
    return await _search(start, end, user_id)


def _cell(value: Any) -> Any:
    """Stop spreadsheet programs from running a name as a formula."""
    text = "" if value is None else value
    return "'" + text if isinstance(text, str) and text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _local(iso: str | None) -> datetime | None:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ) if iso else None


@router.get("/export.csv")
async def export_csv(start: date | None = Query(None, alias="from"), end: date | None = Query(None, alias="to"),
                     user_id: UUID | None = None, _: User = Depends(admin)) -> Response:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Usuario", "Nombre", "Rol", "Fecha", "Entrada", "Salida", "Horas",
                     "Tienda entrada", "Distancia entrada (m)", "Avisos entrada",
                     "Tienda salida", "Distancia salida (m)", "Avisos salida", "Corregido"])
    for r in await _search(start, end, user_id):
        came, left = _local(r["check_in_at"]), _local(r["check_out_at"])
        writer.writerow([_cell(v) for v in (
            r["username"], r["full_name"], r["role"], came.strftime("%Y-%m-%d"), came.strftime("%H:%M"),
            left.strftime("%Y-%m-%d %H:%M") if left else "",
            round((left - came).total_seconds() / 3600, 2) if left else "",
            r["check_in_store"], r["check_in_distance_m"], " ".join(r["check_in_flags"]),
            r["check_out_store"], r["check_out_distance_m"], " ".join(r["check_out_flags"]),
            "sí" if r["edited"] else "")])
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",   # BOM: Excel reads accents
                    headers={"Content-Disposition": 'attachment; filename="asistencia.csv"'})


@router.patch("/{record_id}")
async def correct(record_id: UUID, body: Correction, user: User = Depends(admin)) -> dict:
    found = await _db("POST", "rpc/correct_attendance", json={
        "p_id": str(record_id), "p_editor": user.id, "p_check_in": body.check_in_at.isoformat(),
        "p_check_out": body.check_out_at.isoformat() if body.check_out_at else None,
        "p_reason": body.reason.strip()})
    if not found:
        raise HTTPException(status_code=404, detail="Record not found")
    rows = await _db("GET", "attendance", params={"select": _SELECT, "id": f"eq.{record_id}"})
    return _public(rows[0])


@router.get("/{record_id}/edits")
async def edits(record_id: UUID, _: User = Depends(admin)) -> list[dict]:
    rows = await _db("GET", "attendance_edits", params={
        "select": "edited_at,reason,before,after,profiles!edited_by(username)",
        "attendance_id": f"eq.{record_id}", "order": "edited_at.desc"})
    return [{**r, "edited_by": (r.pop("profiles", None) or {}).get("username")} for r in rows]
