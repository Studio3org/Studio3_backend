"""The venue's pin on create and edit (BACKEND_CHANGES B49), without a database.

Runs with `pytest tests/unit/test_event_coordinates_b49.py --noconftest`.
"""
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.modules.events import events_dao
from src.shared.utils.app_error import AppError


def test_a_pair_of_numbers_in_range_is_kept_as_floats():
    assert events_dao.validate_coordinates(32.7767, -96.797) == (32.7767, -96.797)
    lat, lng = events_dao.validate_coordinates(0, 180)
    assert (lat, lng) == (0.0, 180.0)
    assert isinstance(lat, float) and isinstance(lng, float)
    assert events_dao.validate_coordinates(-90, -180) == (-90.0, -180.0)


def test_neither_is_no_pin():
    assert events_dao.validate_coordinates(None, None) == (None, None)


@pytest.mark.parametrize("lat, lng", [(32.7, None), (None, -96.8)])
def test_half_a_pin_is_refused(lat, lng):
    with pytest.raises(AppError) as err:
        events_dao.validate_coordinates(lat, lng)
    assert err.value.status_code == 400
    assert "together" in err.value.message


@pytest.mark.parametrize("lat, lng", [("32.7", -96.8), (32.7, "west"), (True, 1.0), (1.0, False), ([1], 2), ({}, 2)])
def test_anything_but_numbers_is_refused(lat, lng):
    with pytest.raises(AppError) as err:
        events_dao.validate_coordinates(lat, lng)
    assert err.value.status_code == 400
    assert "numbers" in err.value.message


@pytest.mark.parametrize(
    "lat, lng",
    [(90.01, 0), (-91, 0), (0, 180.5), (0, -181), (math.nan, 0), (0, math.inf), (-math.inf, 1)],
)
def test_out_of_range_is_refused(lat, lng):
    with pytest.raises(AppError) as err:
        events_dao.validate_coordinates(lat, lng)
    assert err.value.status_code == 400
    assert "out of range" in err.value.message


class _Db:
    def __init__(self):
        self.added = []

    def add(self, obj):
        self.added.append(obj)

    def flush(self):
        pass


def _create(**location):
    start = datetime.now(timezone.utc) + timedelta(days=3)
    host = SimpleNamespace(id="00000000-0000-0000-0000-000000000001")
    return events_dao.create_event(
        _Db(), host, title="Open studio", starts_at=start, ends_at=start + timedelta(hours=3),
        commit=False, **location,
    )


def test_create_keeps_a_good_pin():
    event = _create(latitude=32.7767, longitude=-96.797, address="1 Main St, Dallas, TX 75201, USA")
    assert (event.latitude, event.longitude) == (32.7767, -96.797)


def test_create_refuses_a_bad_pin_before_storing_anything():
    db = _Db()
    start = datetime.now(timezone.utc) + timedelta(days=3)
    with pytest.raises(AppError):
        events_dao.create_event(
            db, SimpleNamespace(id="h"), title="Open studio", starts_at=start,
            ends_at=start + timedelta(hours=3), latitude=200, longitude=0, commit=False,
        )
    assert db.added == []
