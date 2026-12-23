"""
Pure helpers for the occasion reminders: tag normalisation, delivery date, send date.

Orders carry a tag like "ocasion: cumpleaños" (older orders) or "ocasion: cumpleanos"
(newer ones). Everything is compared lowercase with accents removed, and anything that
starts with "cumple" / "aniv" is accepted, so small spelling slips still match.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, timedelta

CUMPLEANOS = "cumpleanos"
ANIVERSARIO = "aniversario"

# Exact tag spellings used to ask Shopify for candidates (search is exact-match).
SEARCH_TAGS = ("ocasion: cumpleaños", "ocasion: cumpleanos", "ocasion: aniversario")

SEND_DAYS_BEFORE = 3
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def normalize(text: str) -> str:
    t = unicodedata.normalize("NFD", (text or "").lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", t).strip()


def occasion_value(tags: list[str]) -> str | None:
    """The raw (normalised) value of an "ocasion: <value>" tag, if the order has one."""
    for tag in tags or []:
        t = normalize(tag)
        if t.startswith("ocasion") and ":" in t:
            return t.split(":", 1)[1].strip()
    return None


def classify(value: str | None) -> str | None:
    """Map a normalised occasion value to CUMPLEANOS / ANIVERSARIO, else None."""
    if not value:
        return None
    if value.startswith("cumple"):
        return CUMPLEANOS
    if value.startswith("aniv"):
        return ANIVERSARIO
    return None


def _parse(d: str | None) -> date | None:
    m = _DATE_RE.search(d or "")
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def delivery_date(attributes: dict[str, str], tags: list[str], created_at: str | None) -> tuple[date | None, str]:
    """Delivery date of the original order. Order: DATE attribute, "Entrega:" tag, created_at."""
    d = _parse(attributes.get("DATE"))
    if d:
        return d, "attribute"
    for tag in tags or []:
        if normalize(tag).startswith("entrega"):
            d = _parse(tag)
            if d:
                return d, "tag"
    d = _parse(created_at)
    return (d, "created_at") if d else (None, "none")


def add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # Feb 29 -> Feb 28
        return d.replace(year=d.year + years, day=28)


def send_date(delivery: date) -> date:
    """One year after the original delivery, minus SEND_DAYS_BEFORE days."""
    return add_years(delivery, 1) - timedelta(days=SEND_DAYS_BEFORE)


def clean_first_name(raw: str | None) -> str | None:
    """Fix ALL CAPS / all lowercase names; None when empty."""
    n = re.sub(r"\s+", " ", (raw or "").strip())
    if not n:
        return None
    return n.title() if (n.isupper() or n.islower()) else n
