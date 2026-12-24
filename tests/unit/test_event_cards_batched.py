"""B54: event cards for a whole list in a fixed number of queries, the same cards as before.

`event_card` used to ask for each card's host, tickets, saves, RSVPs and waitlist place one
query at a time (7-9 a card). `event_cards` asks once per kind for the whole list. Runs on
SQLite, no database server, so it also runs with `--noconftest`."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event as sa_event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from src.modules.events import events_controller, events_dao, rsvp_service, ticketing_service, waitlist_service
from src.shared.models.event import Event, EventRsvp, EventSave
from src.shared.models.ticketing import Ticket, TicketType, WaitlistEntry
from src.shared.models.user import User


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(element, compiler, **kw):
    return "JSON"


NOW = datetime(2027, 3, 1, 18, 0, tzinfo=timezone.utc)


def _old_card(db, event, viewer_id):
    """event_card as it was before B54, from the per-card helpers (still used elsewhere)."""
    host = db.get(User, event.host_id)
    card = {
        "id": str(event.id), "title": event.title, "category": event.category, "status": event.status,
        "coverMediaUrl": event.cover_media_url,
        "startsAt": event.starts_at.isoformat() if event.starts_at else None,
        "endsAt": event.ends_at.isoformat() if event.ends_at else None,
        "publishedAt": (event.published_at or event.created_at).isoformat(),
        "timezone": event.timezone,
        **events_controller.event_time.zone_fields(event),
        "venueName": event.venue_name, "city": event.city, "featured": event.featured_at is not None,
        **ticketing_service.card_ticket_fields(db, event, viewer_id),
        "ageLimit": event.age_limit,
        "hostUsername": host.username if host else None, "hostName": host.name if host else None,
        "hostAvatarUrl": host.image if host else None,
        "saved": events_dao.is_saved(db, event.id, viewer_id),
        "capacity": event.capacity,
        "rsvpCount": rsvp_service.going_count(db, event.id),
        "spotsLeft": rsvp_service.spots_left(db, event),
        "isFull": rsvp_service.is_full(db, event),
        "viewerIsGoing": events_controller._viewer_going(db, event.id, viewer_id),
        "isHost": event.host_id == viewer_id,
        "rescheduledAt": event.rescheduled_at.isoformat() if event.rescheduled_at else None,
    }
    view = waitlist_service.card_view(db, event, viewer_id)
    if view is not None:
        card["waitlist"] = view
    return card


@pytest.fixture
def world(monkeypatch):
    engine = create_engine("sqlite://")
    for model in (User, Event, TicketType, Ticket, EventSave, EventRsvp, WaitlistEntry):
        model.__table__.create(engine)
    # The waitlist panel itself (B22) is its own feature; here only whether a card carries it.
    monkeypatch.setattr(waitlist_service, "view", lambda db, event, viewer_id: {"inLine": str(event.id)})
    with Session(engine) as db:
        def user(name):
            u = User(id=uuid.uuid4(), username=name, email=f"{name}@example.com", name=name.title(),
                     image=f"https://media.example.com/{name}/profile/avatar.jpg")
            db.add(u)
            return u

        host, other_host, viewer, someone = user("host"), user("otherhost"), user("viewer"), user("someone")
        db.flush()

        def ev(title, h, capacity=None, **extra):
            e = Event(id=uuid.uuid4(), host_id=h.id, title=title, category="exhibition", status="published",
                      starts_at=NOW + timedelta(days=len(title)), ends_at=NOW + timedelta(days=len(title), hours=3),
                      timezone="America/New_York", venue_name="The Space", city="Austin", capacity=capacity,
                      age_limit="all", refund_policy="none", visibility="public", **extra)
            db.add(e)
            return e

        free = ev("free and open", host)
        paid = ev("paid", host, capacity=50, featured_at=NOW)
        full = ev("full up", other_host, capacity=2)
        closed_paid = ev("paid type closed", other_host)
        mine = ev("viewer hosts this", viewer, capacity=10, rescheduled_at=NOW)
        db.flush()

        db.add_all([
            TicketType(event_id=paid.id, name="General", price_cents=2500),
            TicketType(event_id=free.id, name="Free", price_cents=0),
            TicketType(event_id=closed_paid.id, name="Old", price_cents=1000, closed_at=NOW),
        ])
        order = uuid.uuid4()
        db.add_all([
            Ticket(order_id=order, event_id=paid.id, holder_id=viewer.id, number="S3-T-1", status="valid"),
            Ticket(order_id=order, event_id=paid.id, holder_id=viewer.id, number="S3-T-2", status="checked_in"),
            Ticket(order_id=order, event_id=paid.id, holder_id=viewer.id, number="S3-T-3", status="refunded"),
            Ticket(order_id=order, event_id=paid.id, holder_id=someone.id, number="S3-T-4", status="valid"),
        ])
        db.add_all([EventSave(event_id=free.id, user_id=viewer.id), EventSave(event_id=paid.id, user_id=someone.id)])
        db.add_all([
            EventRsvp(event_id=free.id, user_id=viewer.id, status="going"),
            EventRsvp(event_id=free.id, user_id=someone.id, status="going"),
            EventRsvp(event_id=full.id, user_id=someone.id, status="going"),
            EventRsvp(event_id=full.id, user_id=host.id, status="going"),
            EventRsvp(event_id=paid.id, user_id=viewer.id, status="cancelled"),
        ])
        db.add_all([
            WaitlistEntry(event_id=full.id, user_id=viewer.id, status="waiting", wanted={}),
            WaitlistEntry(event_id=paid.id, user_id=someone.id, status="waiting", wanted={}),
        ])
        db.commit()
        events = [free, paid, full, closed_paid, mine]
        yield db, engine, events, viewer, someone


def _count_queries(engine, run):
    seen = []

    def count(*args, **kwargs):
        seen.append(1)

    sa_event.listen(engine, "before_cursor_execute", count)
    try:
        run()
    finally:
        sa_event.remove(engine, "before_cursor_execute", count)
    return len(seen)


@pytest.mark.parametrize("who", ["viewer", "someone", "guest"])
def test_the_same_cards_as_one_by_one(world, who):
    db, _, events, viewer, someone = world
    viewer_id = {"viewer": viewer.id, "someone": someone.id, "guest": None}[who]

    expected = [_old_card(db, e, viewer_id) for e in events]
    db.expire_all()
    assert events_controller.event_cards(db, events, viewer_id) == expected


def test_what_the_cards_say(world):
    db, _, events, viewer, _ = world
    free, paid, full, closed_paid, mine = events_controller.event_cards(db, events, viewer.id)
    assert (free["isFree"], free["saved"], free["viewerIsGoing"], free["rsvpCount"]) == (True, True, True, 2)
    assert (paid["isFree"], paid["ticketCount"], paid["viewerIsGoing"], paid["featured"]) == (False, 2, False, True)
    assert (full["isFull"], full["spotsLeft"], full["waitlist"]) == (True, 0, {"inLine": full["id"]})
    assert closed_paid["isFree"] is True, "a paid type taken off sale doesn't make it paid"
    assert (mine["isHost"], mine["spotsLeft"]) == (True, 10)
    assert "waitlist" not in paid, "someone else's place in line isn't on my card"


def test_a_fixed_number_of_queries_however_many_cards(world):
    db, engine, events, viewer, _ = world
    viewer_id = viewer.id
    events_controller.event_cards(db, events, viewer_id)  # loads the rows themselves first
    one = _count_queries(engine, lambda: events_controller.event_cards(db, events[:1], viewer_id))
    every = _count_queries(engine, lambda: events_controller.event_cards(db, events, viewer_id))
    guest = _count_queries(engine, lambda: events_controller.event_cards(db, events, None))
    # Hosts, paid types, going counts, and for someone signed in their tickets, saves, RSVPs
    # and places in line: 7 for one card or all five (one by one it was 7-9 a card).
    assert one == every == 7
    assert guest == 3
    old = _count_queries(engine, lambda: [_old_card(db, e, viewer_id) for e in events])
    assert old > every * 3, f"one by one was {old} queries for {len(events)} cards"


def test_no_cards_no_queries(world):
    db, engine, _, viewer, _ = world
    viewer_id = viewer.id
    assert _count_queries(engine, lambda: events_controller.event_cards(db, [], viewer_id)) == 0
