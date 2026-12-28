"""Attendance API against a small in-memory stand-in for the attendance tables."""
import json
import uuid

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.attendance.hours import add_hours, weekly_limit_hours
from api.attendance.location import distance_m, locate
from api.attendance.router import router

app = FastAPI()
app.include_router(router)
client = TestClient(app)

EMPLOYER = {"legal_name": "Flores SA", "rfc": "FSA000101AA1", "registro_patronal": "Y00", "breaks_count_as_work": False}
STORE = {"id": 1, "name": "Centro", "lat": 25.6866, "lng": -100.3161, "radius_m": 150}
HERE = {"lat": 25.6867, "lng": -100.3161, "accuracy_m": 10}
OTHER = {"id": 2, "name": "Norte", "lat": 25.75, "lng": -100.3161, "radius_m": 150}
FAR = {"lat": 25.80, "lng": -100.3161, "accuracy_m": 10}
NOWHERE = {"lat": None, "lng": None, "accuracy_m": None}


@pytest.fixture
def db(fake_supabase, monkeypatch):
    """Extends the fake with /rest/v1/{stores,attendance,rpc/...}."""
    records: list[dict] = []
    incidents: list[dict] = []
    calls: list[httpx.Request] = []
    base = fake_supabase.handle

    def handle(request: httpx.Request) -> httpx.Response:
        path, q = request.url.path, request.url.params
        if path == "/rest/v1/employer":
            return httpx.Response(200, json=[EMPLOYER])
        if path == "/rest/v1/incidents":
            if request.method == "POST":
                incidents.append({"id": len(incidents) + 1, **json.loads(request.content)})
                return httpx.Response(201, json=incidents[-1:])
            found = [i for i in incidents if "user_id" not in q or i["user_id"] == q["user_id"].removeprefix("eq.")]
            return httpx.Response(200, json=[{**i, "profiles": fake_supabase.profiles[i["user_id"]]} for i in found])
        if path == "/rest/v1/attendance_breaks":
            body = json.loads(request.content)
            if request.method == "POST":
                row = next(r for r in records if r["id"] == body["attendance_id"])
                if any(not b["end_at"] for b in row["attendance_breaks"]):
                    return httpx.Response(409, json={"code": "23505"})
                row["attendance_breaks"].append({"start_at": body["start_at"], "end_at": None})
                return httpx.Response(201)
            row = next(r for r in records if r["id"] == q["attendance_id"].removeprefix("eq."))
            ended = [b for b in row["attendance_breaks"] if not b["end_at"]]
            for b in ended:
                b.update(body)
            return httpx.Response(200, json=ended)
        if path == "/rest/v1/rpc/manual_attendance":
            calls.append(request)
            return httpx.Response(200, json=str(uuid.uuid4()))
        if path == "/rest/v1/stores":
            return httpx.Response(200, json=[STORE, OTHER])
        if path == "/rest/v1/rpc/correct_attendance":
            body = json.loads(request.content)
            calls.append(request)
            row = next((r for r in records if r["id"] == body["p_id"]), None)
            if row:
                row.update(check_in_at=body["p_check_in"], check_out_at=body["p_check_out"])
                row["attendance_edits"] = [{"id": 1}]
            return httpx.Response(200, json=bool(row))
        if path != "/rest/v1/attendance":
            return base(request)
        calls.append(request)

        def matches(r):
            if "user_id" in q and r["user_id"] != q["user_id"].removeprefix("eq."):
                return False
            if "id" in q and r["id"] != q["id"].removeprefix("eq."):
                return False
            return not (q.get("check_out_at") == "is.null" and r["check_out_at"])

        def out(rows):
            return [{**r, "profiles": dict(fake_supabase.profiles[r["user_id"]])} for r in rows]

        if request.method == "POST":
            row = json.loads(request.content)
            if any(r["user_id"] == row["user_id"] and not r["check_out_at"] for r in records):
                return httpx.Response(409, json={"code": "23505", "message": "duplicate"})
            row = {"id": str(uuid.uuid4()), "check_out_at": None, "check_out_flags": [], "check_out_store": None,
                   "check_out_distance_m": None, "attendance_edits": [], "attendance_breaks": [], **row}
            records.append(row)
            return httpx.Response(201, json=out([row]))
        found = [r for r in records if matches(r)]
        if request.method == "PATCH":
            for r in found:
                r.update(json.loads(request.content))
        return httpx.Response(200, json=out(found))

    fake_supabase.handle = handle
    from api.common import supabase
    monkeypatch.setattr(supabase, "_transport", httpx.MockTransport(handle))
    fake_supabase.records, fake_supabase.calls = records, calls
    return fake_supabase


def test_check_in_then_out(db):
    me = db.add_user("florista", username="maria")
    came = client.post("/attendance/check-in", json=HERE, headers=me)
    assert came.status_code == 201
    assert came.json()["username"] == "maria"
    assert came.json()["check_in_flags"] == [] and came.json()["check_in_distance_m"] == 11
    assert client.get("/attendance/me", headers=me).json()["open"]["id"] == came.json()["id"]
    assert client.post("/attendance/check-in", json=HERE, headers=me).status_code == 409
    left = client.post("/attendance/check-out", json=FAR, headers=me).json()
    assert left["check_out_at"] >= left["check_in_at"]
    assert left["check_out_flags"] == ["outside_store"]
    assert client.get("/attendance/me", headers=me).json()["open"] is None
    assert client.post("/attendance/check-out", json=HERE, headers=me).status_code == 409


def test_denied_location_is_accepted_and_flagged(db):
    resp = client.post("/attendance/check-in", json=NOWHERE, headers=db.add_user("conductor"))
    assert resp.status_code == 201 and resp.json()["check_in_flags"] == ["no_location"]


def test_the_client_cannot_choose_the_time(db):
    resp = client.post("/attendance/check-in", json={**HERE, "check_in_at": "2001-01-01T00:00:00Z"},
                       headers=db.add_user("florista"))
    assert not resp.json()["check_in_at"].startswith("2001")


@pytest.mark.parametrize("bad", [{"lat": 25.6}, {"lat": 95, "lng": 0}, {"lat": 0, "lng": 0, "accuracy_m": -1}])
def test_bad_positions_are_rejected(db, bad):
    assert client.post("/attendance/check-in", json=bad, headers=db.add_user("florista")).status_code == 422


@pytest.mark.parametrize("role,staff_status,admin_status", [("florista", 200, 403), ("conductor", 200, 403),
                                                            ("manager", 200, 403), ("admin", 200, 200)])
def test_roles(db, role, staff_status, admin_status):
    headers = db.add_user(role)
    assert client.get("/attendance/me", headers=headers).status_code == staff_status
    assert client.get("/attendance", headers=headers).status_code == admin_status
    assert client.get("/attendance/export.csv", headers=headers).status_code == admin_status


def test_login_needed_even_with_the_switch_off(db, monkeypatch):
    monkeypatch.delenv("AUTH_REQUIRED", raising=False)
    for method, path in [("GET", "/attendance"), ("GET", "/attendance/me"), ("POST", "/attendance/check-in")]:
        assert client.request(method, path, json=NOWHERE).status_code == 401


def test_date_range_uses_monterrey_days(db):
    admin = db.add_user("admin")
    client.get("/attendance?from=2026-12-01&to=2026-12-02", headers=admin)
    assert db.calls[-1].url.params.get_list("check_in_at") == [
        "gte.2026-11-30T00:00:00-06:00", "lt.2026-12-03T00:00:00-06:00"]
    assert client.get("/attendance?from=2026-12-02&to=2026-12-01", headers=admin).status_code == 422


def test_correction(db):
    client.post("/attendance/check-in", json=HERE, headers=db.add_user("florista"))
    admin, rid = db.add_user("admin"), db.records[0]["id"]
    body = {"check_in_at": "2026-01-05T09:00:00-06:00", "check_out_at": "2026-01-05T17:00:00-06:00", "reason": "olvido"}
    resp = client.patch(f"/attendance/{rid}", json=body, headers=admin)
    assert resp.status_code == 200 and resp.json()["edited"] is True
    assert client.patch(f"/attendance/{uuid.uuid4()}", json=body, headers=admin).status_code == 404
    for bad in ({**body, "check_out_at": "2026-01-05T08:00:00-06:00"}, {**body, "reason": "  "},
                {**body, "check_in_at": "2026-01-05T09:00:00"}, {**body, "check_out_at": "2999-01-01T00:00:00Z"},
                {k: v for k, v in body.items() if k != "check_out_at"}):
        assert client.patch(f"/attendance/{rid}", json=bad, headers=admin).status_code == 422


def test_csv_neutralises_formulas(db):
    me = db.add_user("florista", username="eva")
    db.profiles["uid-eva"]["full_name"] = "=HYPERLINK(1)"
    client.post("/attendance/check-in", json=HERE, headers=me)
    resp = client.get("/attendance/export.csv", headers=db.add_user("admin"))
    assert resp.headers["content-type"].startswith("text/csv")
    assert "'=HYPERLINK(1)" in resp.text


def test_location_rules():
    assert 110 < distance_m(25.0, -100.0, 25.001, -100.0) < 112
    assert locate(25.6866, -100.3161, 500, [STORE])["flags"] == ["low_accuracy"]
    # ~200 m away with 60 m of uncertainty still counts; with 10 m it does not
    assert locate(25.6884, -100.3161, 60, [STORE])["flags"] == []
    assert locate(25.6884, -100.3161, 10, [STORE])["flags"] == ["outside_store"]
    # a huge error margin cannot excuse a position kilometres away
    assert "outside_store" in locate(25.75, -100.3161, 9000, [STORE])["flags"]
    assert locate(25.0, -100.0, 5, []) == {"distance_m": None, "store": None, "flags": []}


def test_the_picked_location_is_what_gets_checked(db):
    me = db.add_user("florista")
    assert [s["name"] for s in client.get("/attendance/stores", headers=me).json()] == ["Centro", "Norte"]
    # standing at Centro but picking Norte: recorded as Norte and flagged
    came = client.post("/attendance/check-in", json={**HERE, "store_id": 2}, headers=me).json()
    assert came["check_in_store"] == "Norte" and came["check_in_flags"] == ["outside_store"]
    left = client.post("/attendance/check-out", json={**NOWHERE, "store_id": 1}, headers=me).json()
    assert left["check_out_store"] == "Centro" and left["check_out_flags"] == ["no_location"]


def test_unknown_location_is_rejected(db):
    resp = client.post("/attendance/check-in", json={**HERE, "store_id": 99}, headers=db.add_user("florista"))
    assert resp.status_code == 422 and not db.records


def test_stores_for_everyone_signed_in(db):
    assert client.get("/attendance/stores", headers=db.add_user("manager")).status_code == 200
    assert client.get("/attendance/stores", headers=db.add_user("admin")).status_code == 200


def _shift(uid, day, start, end, breaks=()):
    at = lambda t: f"{day}T{t}:00-06:00"
    return {"user_id": uid, "check_in_at": at(start), "check_out_at": at(end) if end else None,
            "breaks": [{"start_at": at(a), "end_at": at(b)} for a, b in breaks]}


def test_daily_overtime_and_breaks():
    r = _shift("a", "2026-12-07", "08:00", "19:00", [("13:00", "14:00")])
    add_hours([r], {"a": 8}, False)
    assert (r["worked_minutes"], r["ordinary_minutes"], r["extra_minutes"], r["break_minutes"]) == (600, 480, 120, 60)
    add_hours([r], {"a": 8}, True)   # breaks that count as work
    assert (r["worked_minutes"], r["extra_minutes"]) == (660, 180)


def test_weekly_limit_follows_the_reform():
    assert [weekly_limit_hours(y) for y in (2026, 2027, 2028, 2029, 2030, 2035)] == [48, 46, 44, 42, 40, 40]
    # Six 8 h days in 2027 = 48 h: the last 2 h are over the 46 h week
    week = [_shift("a", f"2027-01-{d:02d}", "09:00", "17:00") for d in range(4, 10)]
    add_hours(week, {"a": 8}, False)
    assert sum(r["ordinary_minutes"] for r in week) == 46 * 60 and week[-1]["extra_minutes"] == 120


def test_two_shifts_one_day_share_the_daily_hours():
    day = [_shift("a", "2026-12-07", "07:00", "12:00"), _shift("a", "2026-12-07", "13:00", "18:00"),
           _shift("a", "2026-12-08", "09:00", None)]
    add_hours(day, {"a": 8}, False)
    assert [r["extra_minutes"] for r in day] == [0, 120, None]


def test_breaks(db):
    me = db.add_user("manager")
    assert client.post("/attendance/break/start", headers=me).status_code == 409   # not checked in
    client.post("/attendance/check-in", json=HERE, headers=me)
    assert client.post("/attendance/break/end", headers=me).status_code == 409
    assert client.post("/attendance/break/start", headers=me).json()["breaks"][0]["end_at"] is None
    assert client.post("/attendance/break/start", headers=me).status_code == 409
    left = client.post("/attendance/check-out", json=HERE, headers=me).json()
    assert left["breaks"][0]["end_at"] == left["check_out_at"]


def test_incidents(db):
    me, boss = db.add_user("florista", username="eva"), db.add_user("admin")
    assert client.post("/attendance/incidents", json={"type": "retardo", "note": "tráfico"}, headers=me).status_code == 201
    assert client.post("/attendance/incidents", json={"type": "falta", "day": "2026-01-01"}, headers=me).status_code == 403
    assert client.post("/attendance/incidents", json={"type": "nope"}, headers=me).status_code == 422
    absent = {"type": "vacaciones", "user_id": "00000000-0000-0000-0000-000000000000"}
    db.profiles[absent["user_id"]] = {"id": absent["user_id"], "username": "leo", "full_name": "Leo", "role": "conductor"}
    assert client.post("/attendance/incidents", json=absent, headers=boss).status_code == 201
    client.post("/attendance/check-in", json=HERE, headers=me)
    rows = client.get("/attendance?incidents=true", headers=boss).json()
    assert rows[0]["incidents"] == [{"type": "retardo", "note": "tráfico"}]
    text = client.get("/attendance/export.csv", headers=boss).text
    assert "Flores SA" in text and "retardo: tráfico" in text and "Leo" in text and "vacaciones" in text


def test_admin_filters_and_manual_entry(db):
    me, boss = db.add_user("florista", username="eva"), db.add_user("admin")
    db.profiles["uid-eva"].update(curp="CURPX", position="Florista", employee_number=2)
    client.post("/attendance/check-in", json=HERE, headers=me)
    client.post("/attendance/check-out", json=HERE, headers=me)
    assert client.get("/attendance?position=Florista", headers=boss).json()[0]["curp"] == "CURPX"
    assert client.get("/attendance?position=Conductor", headers=boss).json() == []
    assert client.get("/attendance?overtime=true", headers=boss).json() == []
    body = {"user_id": "00000000-0000-0000-0000-000000000000", "check_in_at": "2026-01-05T09:00:00-06:00",
            "check_out_at": "2026-01-05T17:00:00-06:00", "reason": "sin internet"}
    assert client.post("/attendance/manual", json=body, headers=boss).status_code == 201
    assert client.post("/attendance/manual", json=body, headers=me).status_code == 403
