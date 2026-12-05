"""An event's times on its own clock, for the apps (BACKEND_CHANGES B50).

Every time is shown with the event's zone, in that zone ("Sat, Nov 21 · 8:00 PM CST"; ticketing
spec "Time"). `timezone` is an IANA name ("America/Chicago", from the location, B28), which a
phone can't turn into "CST" or the event's clock on its own; this gives it the abbreviation
and the UTC offset at the start and at the end (they differ across a daylight-saving change).
"""
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _zone(name: Optional[str]) -> Optional[ZoneInfo]:
    if not name or "/" not in name and name.upper() != "UTC":
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _offset_minutes(moment: datetime) -> int:
    offset = moment.utcoffset()
    return int(offset.total_seconds() // 60) if offset is not None else 0


def abbreviation(moment: datetime) -> str:
    """"CST" / "CDT"; "GMT-3" or "GMT+5:30" where the zone has no letters ("-03")."""
    name = moment.strftime("%Z")
    if name and name[0] not in "+-":
        return name
    minutes = _offset_minutes(moment)
    sign = "+" if minutes >= 0 else "-"
    hours, rest = divmod(abs(minutes), 60)
    return f"GMT{sign}{hours}" + (f":{rest:02d}" if rest else "")


def zone_fields(event) -> dict:
    """`timezoneAbbr` (at the start), `startsAtUtcOffset` and `endsAtUtcOffset` in minutes.

    An event whose zone is the phone's own abbreviation (no location, older apps) keeps that
    abbreviation with no offsets, so the app shows its times as before."""
    zone = _zone(event.timezone)
    if zone is None:
        name = (event.timezone or "").strip()
        plain = name if name and "/" not in name and len(name) <= 6 else None
        return {"timezoneAbbr": plain, "startsAtUtcOffset": None, "endsAtUtcOffset": None}
    fields = {"timezoneAbbr": None, "startsAtUtcOffset": None, "endsAtUtcOffset": None}
    if event.starts_at is not None:
        start = _aware(event.starts_at).astimezone(zone)
        fields["timezoneAbbr"] = abbreviation(start)
        fields["startsAtUtcOffset"] = _offset_minutes(start)
    if event.ends_at is not None:
        fields["endsAtUtcOffset"] = _offset_minutes(_aware(event.ends_at).astimezone(zone))
    return fields
