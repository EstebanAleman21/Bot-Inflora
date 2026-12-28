"""Split worked time into ordinary and overtime.

Per person: time over their daily hours is overtime; so is ordinary time beyond the legal weekly
maximum (Monday to Sunday). A shift belongs to the day it started. Breaks are subtracted unless
the employer setting says they count as work. This is a record-keeping aid, not payroll.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Monterrey")


def weekly_limit_hours(year: int) -> int:
    """LFT reform of May 2026: 48 h in 2026, two fewer each year down to 40 h from 2030."""
    return max(40, min(48, 48 - 2 * (year - 2026)))


def parse(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def local_day(iso: str) -> date:
    return parse(iso).astimezone(TZ).date()


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def break_minutes(breaks: list[dict], until: str | None) -> int:
    total = 0.0
    for b in breaks:
        end = b["end_at"] or until
        if end:
            total += max(0.0, (parse(end) - parse(b["start_at"])).total_seconds())
    return int(total // 60)


def add_hours(records: list[dict], daily_hours: dict[str, float], breaks_count: bool) -> None:
    """Adds break_minutes, worked_minutes, ordinary_minutes and extra_minutes to each record.
    Open shifts get None. `records` must cover whole weeks from Monday for the weekly limit to hold."""
    day_ordinary: dict[tuple[str, date], int] = {}
    week_ordinary: dict[tuple[str, date], int] = {}
    for r in sorted(records, key=lambda r: parse(r["check_in_at"])):
        r["break_minutes"] = break_minutes(r["breaks"], r["check_out_at"])
        if not r["check_out_at"]:
            r["worked_minutes"] = r["ordinary_minutes"] = r["extra_minutes"] = None
            continue
        worked = int((parse(r["check_out_at"]) - parse(r["check_in_at"])).total_seconds() // 60)
        if not breaks_count:
            worked = max(0, worked - r["break_minutes"])
        day = local_day(r["check_in_at"])
        dkey, wkey = (r["user_id"], day), (r["user_id"], monday(day))
        day_room = round(daily_hours.get(r["user_id"], 8) * 60) - day_ordinary.get(dkey, 0)
        week_room = weekly_limit_hours(day.year) * 60 - week_ordinary.get(wkey, 0)
        ordinary = max(0, min(worked, day_room, week_room))
        day_ordinary[dkey] = day_ordinary.get(dkey, 0) + ordinary
        week_ordinary[wkey] = week_ordinary.get(wkey, 0) + ordinary
        r.update(worked_minutes=worked, ordinary_minutes=ordinary, extra_minutes=worked - ordinary)
