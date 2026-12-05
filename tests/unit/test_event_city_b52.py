"""An event's town for "Near me" (BACKEND_CHANGES B52): the one the app read from the place
search, else read from the address. The place search is OpenStreetMap, whose addresses end
"..., Dallas, Dallas County, Texas, 75207, United States", so the part before the last (B23)
was "75207" (no town) or a region ("İç Anadolu Bölgesi" for an event in Sivas).

Runs without a database: `pytest tests/unit/test_event_city_b52.py --noconftest`.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from flask import Flask

from src.modules.events import events_controller, events_dao

OSM_DALLAS = "Dec on Dragon, 1414, Dragon Street, Design District, Dallas, Dallas County, Texas, 75207, United States"
OSM_SIVAS = "THE MOON, Yenişehir Mahallesi, Sivas Belediyesi, Sivas Merkez, Sivas, İç Anadolu Bölgesi, Türkiye"


class _Db:
    def __init__(self):
        self.added = []

    def add(self, obj):
        self.added.append(obj)

    def flush(self):
        pass


def _create(**fields):
    start = datetime.now(timezone.utc) + timedelta(days=3)
    return events_dao.create_event(
        _Db(), SimpleNamespace(id="00000000-0000-0000-0000-000000000001"), title="Open studio",
        starts_at=start, ends_at=start + timedelta(hours=3), commit=False, **fields,
    )


@pytest.mark.parametrize(
    "city, address, expected",
    [
        ("Dallas", OSM_DALLAS, "Dallas"),
        ("  Sivas ", OSM_SIVAS, "Sivas"),
        (None, "12 Elm St, Dallas, TX", "Dallas"),
        ("", "12 Elm St, Dallas, TX", "Dallas"),
        ("   ", None, None),
        (42, "12 Elm St, Dallas, TX", "Dallas"),
        ("x" * 200, None, "x" * 120),
    ],
)
def test_the_town_sent_wins_else_the_address(city, address, expected):
    assert events_dao.event_city(city, address) == expected


@pytest.mark.parametrize(
    "address, city",
    [
        ("1 Main St, Dallas, TX 75201, USA", "Dallas"),
        ("1 Main St, Dallas, TX 75201, United States", "Dallas"),
        ("12 Elm St, Dallas, TX", "Dallas"),
        ("Dallas, USA", None),
    ],
)
def test_a_trailing_usa_is_not_the_state(address, city):
    assert events_dao.city_from_address(address) == city


def test_create_keeps_the_town_sent():
    assert _create(address=OSM_DALLAS, city="Dallas").city == "Dallas"
    assert _create(address=OSM_SIVAS, city="Sivas").city == "Sivas"
    assert _create(address="12 Elm St, Dallas, TX").city == "Dallas", "an older app"


def _event(**fields):
    base = dict(
        id="e1", status="draft", title="Open studio", description=None, cover_media_url=None,
        category=None, timezone="UTC", venue_name="Dec on Dragon", address="12 Elm St, Dallas, TX",
        city="Dallas", latitude=None, longitude=None, capacity=None,
    )
    base.update(fields)
    return SimpleNamespace(**base)


@pytest.mark.parametrize(
    "body, expected",
    [
        ({"address": OSM_SIVAS, "city": "Sivas"}, "Sivas"),
        ({"address": OSM_DALLAS, "city": "Dallas"}, "Dallas"),
        ({"address": "9 Oak St, Austin, TX"}, "Austin"),
        ({"city": "Fort Worth"}, "Fort Worth"),
        ({"address": None, "city": None}, None),
        ({"title": "Renamed"}, "Dallas"),
    ],
)
def test_patch_sets_the_town(monkeypatch, body, expected):
    event = _event()

    class _Session:
        def commit(self):
            pass

        def refresh(self, _):
            pass

        def close(self):
            pass

    monkeypatch.setattr(events_controller, "SessionLocal", _Session)
    monkeypatch.setattr(events_controller, "_require_editor", lambda db, event_id: (event, "v1"))
    monkeypatch.setattr(events_controller, "event_to_dict", lambda db, e, viewer_id=None: {"city": e.city})
    app = Flask(__name__)
    with app.test_request_context(json=body):
        _, status = events_controller.patch("e1")
    assert status == 200
    assert event.city == expected
