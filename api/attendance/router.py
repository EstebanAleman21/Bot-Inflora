"""
Attendance API. Always needs a login (it is new, so AUTH_REQUIRED does not apply).

  everyone signed in (their own record)
    GET   /attendance/stores        Locations for the dropdown
    GET   /attendance/me            Open shift, recent records, own details and the employer
    POST  /attendance/check-in      {lat, lng, accuracy_m, store_id}: all may be null
    POST  /attendance/check-out     same body; also ends an open break
    POST  /attendance/break/start   and /break/end
    POST  /attendance/incidents     {type, note}: for today (an admin may set user_id and day)
  admin
    GET   /attendance               ?from=&to=&user_id=&position=&overtime=&incidents=   (Monterrey dates)
    GET   /attendance/export.csv    same filters
    GET   /attendance/incidents     ?from=&to=&user_id=&position=
    GET   /attendance/people        Staff list
    POST  /attendance/manual        {user_id, check_in_at, check_out_at, reason}
    PATCH /attendance/{id}          {check_in_at, check_out_at, reason}
    GET   /attendance/{id}/edits    correction history
"""
from __future__ import annotations

import csv
import io
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import AwareDatetime, BaseModel, Field, model_validator

from ..auth.deps import User, current_user
from ..common import supabase
from .hours import TZ, add_hours, local_day, monday
from .location import locate

log = logging.getLogger(__name__)

_PERSON = "username,full_name,role,position,curp,employee_number,daily_hours"
_SELECT = f"*,profiles!user_id({_PERSON}),attendance_edits(id),attendance_breaks(start_at,end_at)"
IncidentType = Literal["retardo", "falta", "permiso", "incapacidad", "vacaciones", "olvido", "falla_sistema", "otro"]
_PAGE = 1000           # PostgREST's default row limit
_MAX_RANGE_DAYS = 366


def _need(*roles: str):
    async def dependency(user: User = Depends(current_user)) -> User:
        if user.role not in roles:
            raise HTTPException(status_code=403, detail="Your role cannot do this")
        return user
    return dependency


staff = _need("admin", "manager", "florista", "conductor")   # everyone records their own day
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


def _position(profile: dict) -> str:
    return profile.get("position") or (profile.get("role") or "").capitalize()


def _public(row: dict) -> dict:
    """Flatten the embedded profile, edits and breaks."""
    profile = row.pop("profiles", None) or {}
    edits = row.pop("attendance_edits", None) or []
    breaks = sorted(row.pop("attendance_breaks", None) or [], key=lambda b: b["start_at"])
    return {**row, "username": profile.get("username"), "full_name": profile.get("full_name"),
            "role": profile.get("role"), "position": _position(profile), "curp": profile.get("curp"),
            "employee_number": profile.get("employee_number"), "daily_hours": profile.get("daily_hours") or 8,
            "edited": bool(edits), "breaks": breaks}


async def _employer() -> dict:
    rows = await _db("GET", "employer", params={"select": "legal_name,rfc,registro_patronal,breaks_count_as_work"})
    return rows[0] if rows else {"legal_name": "", "rfc": "", "registro_patronal": "", "breaks_count_as_work": False}


async def _all(table: str, params: list[tuple[str, Any]]) -> list[dict]:
    rows: list[dict] = []
    while True:
        page = await _db("GET", table, params=params + [("limit", _PAGE), ("offset", len(rows))])
        rows += page
        if len(page) < _PAGE:
            return rows


async def _with_hours(rows: list[dict]) -> list[dict]:
    add_hours(rows, {r["user_id"]: float(r["daily_hours"]) for r in rows}, (await _employer())["breaks_count_as_work"])
    return rows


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
async def list_stores(_: User = Depends(staff)) -> list[dict]:
    return await _stores()


@router.get("/me")
async def my_attendance(user: User = Depends(staff)) -> dict:
    mine = {"select": _SELECT, "user_id": f"eq.{user.id}"}
    opened = await _db("GET", "attendance", params={**mine, "check_out_at": "is.null"})
    # Two whole weeks, so the weekly limit is applied correctly to what is shown.
    since = datetime.combine(monday(datetime.now(TZ).date()) - timedelta(days=7), time.min, TZ).isoformat()
    recent = await _db("GET", "attendance", params={**mine, "check_in_at": f"gte.{since}",
                                                   "order": "check_in_at.desc", "limit": 30})
    profile = await _db("GET", "profiles", params={"select": _PERSON, "id": f"eq.{user.id}"})
    me = profile[0] if profile else {}
    return {"open": (await _with_hours([_public(opened[0])]))[0] if opened else None,
            "recent": (await _with_hours([_public(r) for r in recent]))[:10],
            "person": {"full_name": user.full_name, "curp": me.get("curp"), "position": _position(me or {"role": user.role}),
                       "employee_number": me.get("employee_number")},
            "employer": await _employer()}


async def _open_shift(user_id: str) -> dict:
    rows = await _db("GET", "attendance", params={"select": _SELECT, "user_id": f"eq.{user_id}", "check_out_at": "is.null"})
    if not rows:
        raise HTTPException(status_code=409, detail="There is no open shift")
    return rows[0]


@router.post("/break/start", status_code=201)
async def start_break(user: User = Depends(staff)) -> dict:
    shift = await _open_shift(user.id)
    await _db("POST", "attendance_breaks", json={"attendance_id": shift["id"],
                                                "start_at": datetime.now(timezone.utc).isoformat()})
    return _public(await _open_shift(user.id))


@router.post("/break/end")
async def end_break(user: User = Depends(staff)) -> dict:
    shift = await _open_shift(user.id)
    ended = await _db("PATCH", "attendance_breaks", params={"attendance_id": f"eq.{shift['id']}", "end_at": "is.null"},
                      json={"end_at": datetime.now(timezone.utc).isoformat()}, headers={"Prefer": "return=representation"})
    if not ended:
        raise HTTPException(status_code=409, detail="There is no open break")
    return _public(await _open_shift(user.id))


class Incident(BaseModel):
    type: IncidentType
    note: str = Field(default="", max_length=500)
    user_id: UUID | None = None   # admin only
    day: date | None = None       # admin only


@router.post("/incidents", status_code=201)
async def add_incident(body: Incident, user: User = Depends(staff)) -> dict:
    if user.role != "admin" and (body.user_id or body.day):
        raise HTTPException(status_code=403, detail="Only an admin can report for someone else or another day")
    row = {"user_id": str(body.user_id or user.id), "day": (body.day or datetime.now(TZ).date()).isoformat(),
           "type": body.type, "note": body.note.strip(), "created_by": user.id}
    saved = await _db("POST", "incidents", json=row, headers={"Prefer": "return=representation"})
    return saved[0]


@router.post("/check-in", status_code=201)
async def check_in(pos: Position, user: User = Depends(staff)) -> dict:
    row = {"user_id": user.id, **await _stamp("check_in", pos)}
    saved = await _db("POST", "attendance", params={"select": _SELECT}, json=row,
                      headers={"Prefer": "return=representation"})
    return _public(saved[0])


@router.post("/check-out")
async def check_out(pos: Position, user: User = Depends(staff)) -> dict:
    stamp = await _stamp("check_out", pos)
    opened = await _db("GET", "attendance", params={"select": "id", "user_id": f"eq.{user.id}", "check_out_at": "is.null"})
    if opened:   # leaving during a break ends it at the same moment
        await _db("PATCH", "attendance_breaks", params={"attendance_id": f"eq.{opened[0]['id']}", "end_at": "is.null"},
                  json={"end_at": stamp["check_out_at"]})
    saved = await _db("PATCH", "attendance",
                      params={"select": _SELECT, "user_id": f"eq.{user.id}", "check_out_at": "is.null"},
                      json=stamp, headers={"Prefer": "return=representation"})
    if not saved:
        raise HTTPException(status_code=409, detail="There is no open shift")
    return _public(saved[0])


def _range(start: date | None, end: date | None) -> tuple[date, date]:
    end = end or datetime.now(TZ).date()
    start = start or end - timedelta(days=6)
    if not 0 <= (end - start).days <= _MAX_RANGE_DAYS:
        raise HTTPException(status_code=422, detail="Invalid date range (at most one year)")
    return start, end


class Filters:
    def __init__(self, start: date | None = Query(None, alias="from"), end: date | None = Query(None, alias="to"),
                 user_id: UUID | None = None, position: str | None = None,
                 overtime: bool = False, incidents: bool = False):
        self.start, self.end = _range(start, end)
        self.user_id, self.position = user_id, position
        self.overtime, self.incidents = overtime, incidents


async def _incidents(f: Filters) -> list[dict]:
    params: list[tuple[str, Any]] = [("select", f"*,profiles!user_id({_PERSON})"), ("day", f"gte.{f.start}"),
                                     ("day", f"lte.{f.end}"), ("order", "day.desc,id")]
    if f.user_id:
        params.append(("user_id", f"eq.{f.user_id}"))
    out = []
    for row in await _all("incidents", params):
        p = row.pop("profiles", None) or {}
        if not f.position or _position(p) == f.position:
            out.append({**row, "full_name": p.get("full_name"), "username": p.get("username"),
                        "position": _position(p), "curp": p.get("curp"), "employee_number": p.get("employee_number")})
    return out


async def _search(f: Filters) -> list[dict]:
    # From the Monday of the first week, so weekly overtime is right even mid-week.
    since = datetime.combine(monday(f.start), time.min, TZ).isoformat()
    until = datetime.combine(f.end + timedelta(days=1), time.min, TZ).isoformat()
    params: list[tuple[str, Any]] = [("select", _SELECT), ("check_in_at", f"gte.{since}"),
                                     ("check_in_at", f"lt.{until}"), ("order", "check_in_at.desc,id")]
    if f.user_id:
        params.append(("user_id", f"eq.{f.user_id}"))
    rows = await _with_hours([_public(r) for r in await _all("attendance", params)])
    reported: dict[tuple[str, str], list[dict]] = {}
    for i in await _incidents(f):
        reported.setdefault((i["user_id"], i["day"]), []).append({"type": i["type"], "note": i["note"]})
    out = []
    for r in rows:
        day = local_day(r["check_in_at"])
        r["incidents"] = reported.get((r["user_id"], day.isoformat()), [])
        if day < f.start or (f.position and r["position"] != f.position):
            continue
        if f.overtime and not r["extra_minutes"]:
            continue
        flagged = r["incidents"] or r["check_in_flags"] or r["check_out_flags"] or r["edited"]
        if f.incidents and not flagged:
            continue
        out.append(r)
    return out


@router.get("")
async def list_attendance(f: Filters = Depends(), _: User = Depends(admin)) -> list[dict]:
    return await _search(f)


@router.get("/incidents")
async def list_incidents(f: Filters = Depends(), _: User = Depends(admin)) -> list[dict]:
    return await _incidents(f)


@router.get("/employer")
async def employer(_: User = Depends(admin)) -> dict:
    return await _employer()


@router.get("/people")
async def people(_: User = Depends(admin)) -> list[dict]:
    rows = await _db("GET", "profiles", params={"select": "id," + _PERSON, "active": "is.true", "order": "full_name"})
    return [{"id": p["id"], "full_name": p["full_name"] or p["username"], "position": _position(p)} for p in rows]


def _cell(value: Any) -> Any:
    """Stop spreadsheet programs from running a name as a formula."""
    text = "" if value is None else value
    return "'" + text if isinstance(text, str) and text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _local(iso: str | None) -> datetime | None:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ) if iso else None


def _clock(iso: str | None) -> str:
    return _local(iso).strftime("%H:%M:%S") if iso else ""


def _hhmm(minutes: int | None) -> str:
    return "" if minutes is None else f"{minutes // 60}:{minutes % 60:02d}"


def _incident_text(items: list[dict]) -> str:
    return "; ".join(f"{i['type']}: {i['note']}" if i["note"] else i["type"] for i in items)


@router.get("/export.csv")
async def export_csv(f: Filters = Depends(), _: User = Depends(admin)) -> Response:
    boss = await _employer()
    head = [boss["legal_name"], boss["rfc"], boss["registro_patronal"]]
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Patrón", "RFC patrón", "Registro patronal", "Núm. empleado", "Nombre", "CURP", "Puesto",
                     "Fecha", "Inicio de jornada", "Fecha de conclusión", "Conclusión de jornada", "Periodos de descanso",
                     "Descanso (h:mm)", "Horas trabajadas", "Horas ordinarias", "Horas extraordinarias", "Incidencias",
                     "Lugar entrada", "Distancia entrada (m)", "Avisos entrada",
                     "Lugar salida", "Distancia salida (m)", "Avisos salida", "Corregido"])

    def write(cells: list) -> None:
        writer.writerow([_cell(v) for v in cells])

    rows = await _search(f)
    for r in rows:
        write(head + [
            r["employee_number"], r["full_name"] or r["username"], r["curp"], r["position"],
            local_day(r["check_in_at"]).isoformat(), _clock(r["check_in_at"]),
            local_day(r["check_out_at"]).isoformat() if r["check_out_at"] else "", _clock(r["check_out_at"]),
            " | ".join(f"{_clock(b['start_at'])}-{_clock(b['end_at'])}" for b in r["breaks"]),
            _hhmm(r["break_minutes"]), _hhmm(r["worked_minutes"]), _hhmm(r["ordinary_minutes"]),
            _hhmm(r["extra_minutes"]), _incident_text(r["incidents"]),
            r["check_in_store"], r["check_in_distance_m"], " ".join(r["check_in_flags"]),
            r["check_out_store"], r["check_out_distance_m"], " ".join(r["check_out_flags"]),
            "sí" if r["edited"] else ""])
    # Days with an incident and no shift (absence, leave, holidays) belong in the record too.
    if not f.overtime:
        worked = {(r["user_id"], local_day(r["check_in_at"]).isoformat()) for r in rows}
        for i in await _incidents(f):
            if (i["user_id"], i["day"]) not in worked:
                write(head + [i["employee_number"], i["full_name"] or i["username"], i["curp"], i["position"], i["day"],
                              "", "", "", "", "", "", "", "", _incident_text([i])] + [""] * 7)
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",   # BOM: Excel reads accents
                    headers={"Content-Disposition": 'attachment; filename="asistencia.csv"'})


class ManualRecord(Correction):
    user_id: UUID


@router.post("/manual", status_code=201)
async def manual(body: ManualRecord, user: User = Depends(admin)) -> dict:
    record_id = await _db("POST", "rpc/manual_attendance", json={
        "p_user": str(body.user_id), "p_editor": user.id, "p_check_in": body.check_in_at.isoformat(),
        "p_check_out": body.check_out_at.isoformat() if body.check_out_at else None,
        "p_reason": body.reason.strip()})
    return {"id": record_id}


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
