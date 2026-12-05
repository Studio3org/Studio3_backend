"""The venue's pin on create and edit over HTTP (BACKEND_CHANGES B49). Needs the test database
(`studio3_test`); the rules themselves are in tests/unit/test_event_coordinates_b49.py."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from src.shared.models.event import Event
from tests.factories import make_user


def _body(**extra):
    start = datetime.now(timezone.utc) + timedelta(days=5)
    return {"title": "Open studio", "startsAt": start.isoformat(),
            "endsAt": (start + timedelta(hours=3)).isoformat(), **extra}


def test_a_good_pin_is_kept_and_sent_back(db, client, auth_headers):
    host = make_user(db, seller=True)
    created = client.post("/api/events", headers=auth_headers(host),
                          json=_body(latitude=32.7767, longitude=-96.797))
    assert created.status_code == 201, created.get_json()
    data = created.get_json()["data"]
    assert (data["latitude"], data["longitude"]) == (32.7767, -96.797)


@pytest.mark.parametrize("pin", [
    {"latitude": 32.7},                       # half a pin
    {"latitude": "32.7", "longitude": -96.8},  # a string
    {"latitude": 95, "longitude": -96.8},      # out of range
])
def test_a_bad_pin_is_a_400_and_nothing_is_made(db, client, auth_headers, pin):
    host = make_user(db, seller=True)
    response = client.post("/api/events", headers=auth_headers(host), json=_body(**pin))
    assert response.status_code == 400, response.get_json()
    made = db.execute(select(func.count()).select_from(Event).where(Event.host_id == host.id)).scalar()
    assert made == 0


def test_edit_checks_the_pair_and_null_clears_it(db, client, auth_headers):
    host = make_user(db, seller=True)
    event_id = client.post("/api/events", headers=auth_headers(host),
                           json=_body(latitude=30.2672, longitude=-97.7431)).get_json()["data"]["id"]

    # One half moves the pin, with the stored other half.
    moved = client.patch(f"/api/events/{event_id}", headers=auth_headers(host), json={"latitude": 30.3})
    assert moved.status_code == 200, moved.get_json()
    assert (moved.get_json()["data"]["latitude"], moved.get_json()["data"]["longitude"]) == (30.3, -97.7431)

    bad = client.patch(f"/api/events/{event_id}", headers=auth_headers(host), json={"longitude": 200})
    assert bad.status_code == 400
    kept = client.get(f"/api/events/{event_id}", headers=auth_headers(host)).get_json()["data"]
    assert kept["longitude"] == -97.7431

    half = client.patch(f"/api/events/{event_id}", headers=auth_headers(host), json={"latitude": None})
    assert half.status_code == 400, "clearing one half leaves half a pin"

    cleared = client.patch(f"/api/events/{event_id}", headers=auth_headers(host),
                           json={"latitude": None, "longitude": None})
    assert cleared.status_code == 200
    assert cleared.get_json()["data"]["latitude"] is None
