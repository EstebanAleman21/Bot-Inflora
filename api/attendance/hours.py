"""Hours worked and weekly overtime.

Overtime is whatever goes over 48 hours in a week (Monday to Sunday). A shift belongs to the day it
started. Breaks are not tracked. This is a record-keeping aid, not payroll.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Monterrey")
WEEKLY_LIMIT_MINUTES = 48 * 60


def parse(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def local_day(iso: str) -> date:
    return parse(iso).astimezone(TZ).date()


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def add_hours(records: list[dict]) -> None:
    """Adds worked_minutes, week_minutes (running total), ordinary_minutes and extra_minutes.
    Open shifts get None. `records` must start on a Monday for the weekly total to be complete."""
    totals: dict[tuple[str, date], int] = {}
    for r in sorted(records, key=lambda r: parse(r["check_in_at"])):
        if not r["check_out_at"]:
            r.update(worked_minutes=None, week_minutes=None, ordinary_minutes=None, extra_minutes=None)
            continue
        worked = int((parse(r["check_out_at"]) - parse(r["check_in_at"])).total_seconds() // 60)
        week = (r["user_id"], monday(local_day(r["check_in_at"])))
        before = totals.get(week, 0)
        totals[week] = total = before + worked
        extra = max(0, total - max(before, WEEKLY_LIMIT_MINUTES))   # only the part of this shift past 48 h
        r.update(worked_minutes=worked, week_minutes=total, ordinary_minutes=worked - extra, extra_minutes=extra)
