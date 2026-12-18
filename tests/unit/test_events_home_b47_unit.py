"""The Events tab's Home order (BACKEND_CHANGES B47, testing fix #21), without a database.

Runs with `pytest tests/unit/test_events_home_b47.py --noconftest`; browse and `?scope=home`
against Postgres are in tests/api/test_events_home_b47.py.
"""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from flask import Flask

from src.modules.events import event_discovery, events_controller
from src.modules.events.event_discovery import EventFacts, HomeSignals, rank_home_events
from src.shared.utils.app_error import AppError

NOW = datetime(2026, 12, 4, 15, tzinfo=timezone.utc)
DALLAS = (32.78, -96.80)
FORT_WORTH = (32.75, -97.33)  # about 50 km
AUSTIN = (30.27, -97.74)  # about 290 km


def _event(days, *, hours=0, category="other", at=None, tz="America/Chicago"):
    lat, lng = at or (None, None)
    return SimpleNamespace(
        id=uuid.uuid4(),
        host_id=uuid.uuid4(),
        starts_at=NOW + timedelta(days=days, hours=hours),
        category=category,
        latitude=lat,
        longitude=lng,
        timezone=tz,
    )


def test_each_signal_outranks_all_the_weaker_ones_together():
    friend = uuid.uuid4()
    followed = _event(30)
    medium_role_near = _event(2, category="auction", at=FORT_WORTH)
    medium = _event(20)
    role_near = _event(1, category="market", at=FORT_WORTH)
    role = _event(3, category="popup")
    near = _event(4, at=FORT_WORTH)
    nothing = _event(0, hours=1)
    facts = {
        followed.id: EventFacts(people={followed.host_id, friend}),
        medium_role_near.id: EventFacts(mediums={"Oil"}),
        medium.id: EventFacts(mediums={"oil"}),
    }
    signals = HomeSignals(
        followed={friend}, mediums=["Oil"], roles=["collector"], lat=DALLAS[0], lng=DALLAS[1]
    )

    ranked = rank_home_events(
        [nothing, near, role, role_near, medium, medium_role_near, followed], facts, signals
    )

    assert ranked == [followed, medium_role_near, medium, role_near, role, near, nothing]


def test_a_followed_artist_on_the_bill_counts_as_much_as_the_host():
    friend = uuid.uuid4()
    hosted, billed, other = _event(9), _event(8), _event(1)
    facts = {
        hosted.id: EventFacts(people={friend}),
        billed.id: EventFacts(people={billed.host_id, friend}),
    }

    ranked = rank_home_events([other, hosted, billed], facts, HomeSignals(followed={friend}))

    assert ranked == [billed, hosted, other]


@pytest.mark.parametrize(
    "roles, category, selling, fits",
    [
        (["collector"], "auction", False, True),
        (["collector"], "market", False, True),
        (["collector"], "popup", False, True),
        (["collector"], "exhibition", True, True),  # work for sale or bid on its bill
        (["collector"], "exhibition", False, False),
        (["artist"], "exhibition", False, True),  # an opening
        (["artist"], "gallery_walk", False, True),
        (["artist"], "workshop", False, True),  # community
        (["artist"], "talks_panels", False, True),
        (["artist"], "auction", False, False),
        (["enthusiast"], "auction", True, False),
        (["artist", "collector"], "auction", False, True),
    ],
)
def test_what_brings_you(roles, category, selling, fits):
    event = _event(5, category=category)
    score = event_discovery.home_score(event, EventFacts(selling=selling), HomeSignals(roles=roles))
    assert (score == event_discovery.W_ROLE) is fits


def test_mediums_match_whatever_the_case():
    event = _event(5)
    assert event_discovery.home_score(
        event, EventFacts(mediums={"Photography "}), HomeSignals(mediums=["photography"])
    ) == event_discovery.W_MEDIUM


def test_with_nothing_to_go_on_it_is_by_day_then_nearest_then_soonest():
    # Same local day (Chicago): the near one first, then the far one, then no location.
    morning_far = _event(1, hours=0, at=AUSTIN)
    evening_near = _event(1, hours=6, at=FORT_WORTH)
    noon_unknown = _event(1, hours=2)
    tomorrow_near = _event(2, at=DALLAS)
    signals = HomeSignals(lat=DALLAS[0], lng=DALLAS[1])

    ranked = rank_home_events([tomorrow_near, noon_unknown, morning_far, evening_near], {}, signals)

    assert ranked == [evening_near, morning_far, noon_unknown, tomorrow_near]


def test_with_nothing_and_no_location_it_is_the_soonest():
    later, sooner = _event(9), _event(3)
    assert rank_home_events([later, sooner], {}, HomeSignals()) == [sooner, later]


def test_only_enthusiast_is_no_history():
    assert not HomeSignals(roles=["enthusiast", None]).has_history
    assert HomeSignals(roles=["artist"]).has_history


def test_the_day_is_the_events_own():
    # 03:00 UTC on the 5th is still the 4th in Chicago.
    late = SimpleNamespace(starts_at=datetime(2026, 12, 5, 3, tzinfo=timezone.utc), timezone="America/Chicago")
    assert str(event_discovery._local_day(late)) == "2026-12-04"
    odd = SimpleNamespace(starts_at=datetime(2026, 12, 5, 3, tzinfo=timezone.utc), timezone="Not/AZone")
    assert str(event_discovery._local_day(odd)) == "2026-12-05"


# --- ?lat=&lng= ----------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "query, expected",
    [
        ("", (None, None)),
        ("?lat=32.78&lng=-96.8", (32.78, -96.8)),
    ],
)
def test_the_location_args(query, expected):
    with Flask(__name__).test_request_context(f"/api/events/browse{query}"):
        assert events_controller._location_args() == expected


@pytest.mark.parametrize("query", ["?lat=32.7", "?lng=1", "?lat=x&lng=1", "?lat=91&lng=0", "?lat=0&lng=181"])
def test_a_bad_location_is_a_400(query):
    with Flask(__name__).test_request_context(f"/api/events/browse{query}"):
        with pytest.raises(AppError) as err:
            events_controller._location_args()
    assert err.value.status_code == 400
