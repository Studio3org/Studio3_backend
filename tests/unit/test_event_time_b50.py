"""An event's times on its own clock for the apps (BACKEND_CHANGES B50), without a database.

Runs with `pytest tests/unit/test_event_time_b50.py --noconftest`.
"""
from datetime import datetime, timezone
from types import SimpleNamespace

from src.modules.events import event_time


def _event(tz, start, end=None):
    return SimpleNamespace(timezone=tz, starts_at=start, ends_at=end or start)


def test_chicago_in_winter_is_cst_six_hours_behind():
    start = datetime(2037, 11, 22, 2, 0, tzinfo=timezone.utc)  # Sat 8 PM in Dallas
    assert event_time.zone_fields(_event("America/Chicago", start)) == {
        "timezoneAbbr": "CST", "startsAtUtcOffset": -360, "endsAtUtcOffset": -360,
    }


def test_chicago_in_summer_is_cdt():
    start = datetime(2037, 7, 11, 1, 0, tzinfo=timezone.utc)
    fields = event_time.zone_fields(_event("America/Chicago", start))
    assert (fields["timezoneAbbr"], fields["startsAtUtcOffset"]) == ("CDT", -300)


def test_a_run_across_the_clock_change_has_two_offsets():
    start = datetime(2037, 10, 30, 15, 0, tzinfo=timezone.utc)   # CDT
    end = datetime(2037, 11, 10, 23, 0, tzinfo=timezone.utc)     # CST
    fields = event_time.zone_fields(_event("America/Chicago", start, end))
    assert fields == {"timezoneAbbr": "CDT", "startsAtUtcOffset": -300, "endsAtUtcOffset": -360}


def test_zones_without_letters_read_as_gmt_offsets():
    start = datetime(2037, 3, 1, 12, 0, tzinfo=timezone.utc)
    assert event_time.zone_fields(_event("America/Sao_Paulo", start))["timezoneAbbr"] == "GMT-3"
    india = event_time.zone_fields(_event("Asia/Kolkata", start))
    assert (india["timezoneAbbr"], india["startsAtUtcOffset"]) == ("IST", 330)
    nepal = event_time.zone_fields(_event("Asia/Kathmandu", start))
    assert (nepal["timezoneAbbr"], nepal["startsAtUtcOffset"]) == ("GMT+5:45", 345)


def test_a_stored_time_without_a_zone_is_utc():
    start = datetime(2037, 11, 22, 2, 0)  # naive, as an older row might be
    assert event_time.zone_fields(_event("America/Chicago", start))["startsAtUtcOffset"] == -360


def test_utc():
    start = datetime(2037, 1, 1, tzinfo=timezone.utc)
    assert event_time.zone_fields(_event("UTC", start)) == {
        "timezoneAbbr": "UTC", "startsAtUtcOffset": 0, "endsAtUtcOffset": 0,
    }


def test_the_phones_own_abbreviation_is_kept_with_no_offsets():
    start = datetime(2037, 1, 1, tzinfo=timezone.utc)
    assert event_time.zone_fields(_event("CST", start)) == {
        "timezoneAbbr": "CST", "startsAtUtcOffset": None, "endsAtUtcOffset": None,
    }


def test_no_zone_or_an_unknown_one_gives_nothing():
    start = datetime(2037, 1, 1, tzinfo=timezone.utc)
    empty = {"timezoneAbbr": None, "startsAtUtcOffset": None, "endsAtUtcOffset": None}
    assert event_time.zone_fields(_event(None, start)) == empty
    assert event_time.zone_fields(_event("", start)) == empty
    assert event_time.zone_fields(_event("Mars/Olympus_Mons", start)) == empty
    assert event_time.zone_fields(_event("Pacific Standard Time (long)", start)) == empty
