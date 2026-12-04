"""The Events tab's Home (BACKEND_CHANGES B47). Needs the `studio3_test` database; the ranking
itself is checked without one in tests/unit/test_events_home_b47.py."""
import uuid
from datetime import timedelta

from src.shared.models.block import Block
from src.shared.models.event import EventPiece
from src.shared.models.social import Follow
from tests.factories import make_event, make_event_participant, make_piece, make_user


def _published(db, host, **kw):
    return make_event(db, host, status="published", category=kw.pop("category", "other"), **kw)


def _ids(cards):
    return [c["id"] for c in cards]


def test_signed_out_home_is_by_date(db, client):
    host = make_user(db)
    later = _published(db, host, starts_in=timedelta(days=9))
    sooner = _published(db, host, starts_in=timedelta(days=2))

    body = client.get("/api/events/browse").get_json()["data"]

    home = _ids(body["home"])
    assert home.index(str(sooner.id)) < home.index(str(later.id))


def test_home_puts_followed_artists_then_mediums_then_what_brings_you(db, client, auth_headers):
    viewer = make_user(db)
    viewer.roles = ["collector"]
    viewer.taste_preferences = {"mediums": ["Photography"]}
    friend, stranger = make_user(db), make_user(db)
    db.add(Follow(id=uuid.uuid4(), follower_id=viewer.id, following_id=friend.id, status="accepted"))
    db.commit()

    plain = _published(db, stranger, title="Plain", starts_in=timedelta(days=1))
    auction = _published(db, stranger, title="Auction", category="auction", starts_in=timedelta(days=3))
    photos = _published(db, stranger, title="Photos", starts_in=timedelta(days=5))
    shot = make_piece(db, stranger, medium="Photography", is_for_sale=False)
    db.add(EventPiece(id=uuid.uuid4(), event_id=photos.id, piece_id=shot.id, mode="featured"))
    billed = _published(db, stranger, title="Friend on the bill", starts_in=timedelta(days=20))
    make_event_participant(db, billed, friend)
    db.commit()

    body = client.get("/api/events/browse", headers=auth_headers(viewer)).get_json()["data"]

    order = [i for i in _ids(body["home"]) if i in {str(e.id) for e in (plain, auction, photos, billed)}]
    assert order == [str(billed.id), str(photos.id), str(auction.id), str(plain.id)]
    # Upcoming stays by date.
    upcoming = _ids(body["upcoming"])
    assert upcoming.index(str(plain.id)) < upcoming.index(str(billed.id))


def test_see_all_has_the_same_order_and_blocked_hosts_never_show(db, client, auth_headers):
    viewer, friend, blocked = make_user(db), make_user(db), make_user(db)
    db.add(Follow(id=uuid.uuid4(), follower_id=viewer.id, following_id=friend.id, status="accepted"))
    db.add(Block(id=uuid.uuid4(), blocker_id=blocked.id, blocked_id=viewer.id))
    db.commit()
    soon = _published(db, make_user(db), starts_in=timedelta(days=1))
    theirs = _published(db, friend, starts_in=timedelta(days=12))
    hidden = _published(db, blocked, starts_in=timedelta(days=2))
    headers = auth_headers(viewer)

    browse = _ids(client.get("/api/events/browse", headers=headers).get_json()["data"]["home"])
    see_all = _ids(client.get("/api/events?scope=home&limit=50", headers=headers).get_json()["data"]["events"])

    assert browse.index(str(theirs.id)) < browse.index(str(soon.id))
    assert see_all[: len(browse)] == browse
    assert str(hidden.id) not in browse + see_all


def test_a_bad_location_is_a_400(client):
    assert client.get("/api/events/browse?lat=95&lng=0").status_code == 400
