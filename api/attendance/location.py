"""Compare a reported position with the stores. Nothing is ever refused: doubts are flagged."""
from __future__ import annotations

from math import asin, cos, radians, sin, sqrt

LOW_ACCURACY_M = 150     # a worse fix than this is flagged
ACCURACY_SLACK_M = 100   # how much of the phone's error margin counts in the person's favour


def distance_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle (haversine) distance in metres."""
    a = sin(radians(lat2 - lat1) / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(radians(lng2 - lng1) / 2) ** 2
    return 2 * 6_371_000 * asin(sqrt(a))


def locate(lat: float | None, lng: float | None, accuracy_m: float | None, stores: list[dict]) -> dict:
    """Returns distance_m and store (nearest, or None without stores/position) and flags."""
    if lat is None or lng is None:
        return {"distance_m": None, "store": None, "flags": ["no_location"]}
    flags = ["low_accuracy"] if accuracy_m is not None and accuracy_m > LOW_ACCURACY_M else []
    if not stores:
        return {"distance_m": None, "store": None, "flags": flags}
    measured = [(distance_m(lat, lng, s["lat"], s["lng"]), s) for s in stores]
    slack = min(accuracy_m or 0, ACCURACY_SLACK_M)
    if not any(d - slack <= s["radius_m"] for d, s in measured):
        flags.append("outside_store")
    d, nearest = min(measured, key=lambda m: m[0])
    return {"distance_m": round(d), "store": nearest["name"], "flags": flags}
