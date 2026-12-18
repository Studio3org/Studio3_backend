"""The event detail's bill and people without asking the same thing over and over.

The bill (`lineup`) read each piece and then its artist with a query each, one after another:
two queries a piece. Whether the viewer may edit the event was asked three times, once each by
the people, the bill and `viewerCanEdit`, and the viewer's ticket count twice. Now the bill's
pieces and artists are loaded in two queries, and the edit check and the ticket count are
reused. The output is unchanged.

Runs on SQLite, no database server: `pytest tests/unit/test_event_detail_queries.py --noconftest`.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event as sa_event
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from src.modules.events import events_controller, people_service, ticketing_service, waitlist_service
from src.shared.models.event import Event, EventParticipant, EventPiece
from src.shared.models.piece import Piece
from src.shared.models.ticketing import (
    Ticket, TicketOrder, TicketOrderItem, TicketType, WaitlistEntry, WaitlistHold,
)
from src.shared.models.user import User


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(element, compiler, **kw):
    return "JSON"


@compiles(ARRAY, "sqlite")
def _array_on_sqlite(element, compiler, **kw):
    return "JSON"  # left empty here: SQLite only needs to create the column


NOW = datetime(2027, 3, 1, 18, 0, tzinfo=timezone.utc)


@pytest.fixture
def world():
    engine = create_engine("sqlite://")
    for model in (User, Event, Piece, EventPiece, EventParticipant):
        model.__table__.create(engine)
    with Session(engine) as db:
        def user(name):
            u = User(id=uuid.uuid4(), username=name, email=f"{name}@example.com", name=name.title())
            db.add(u)
            return u

        host, cohost, viewer = user("host"), user("cohost"), user("viewer")
        artists = [user(f"artist{i}") for i in range(3)]
        db.flush()
        event = Event(id=uuid.uuid4(), host_id=host.id, title="Spring show", category="exhibition",
                      status="published", starts_at=NOW + timedelta(days=3),
                      ends_at=NOW + timedelta(days=3, hours=3), timezone="America/New_York",
                      age_limit="all", refund_policy="none", visibility="public")
        db.add(event)
        db.flush()
        for i in range(5):
            piece = Piece(id=uuid.uuid4(), user_id=artists[i % 3].id, title=f"Piece {i}",
                          media_url=f"https://media.example.com/p{i}.jpg", media_type="image",
                          year_created=2020 + i, medium="oil")
            db.add(piece)
            db.flush()
            db.add(EventPiece(event_id=event.id, piece_id=piece.id, mode="sale", price_cents=1000 * (i + 1),
                              delivery_mode="pickup", sort_order=i,
                              approval_status="approved" if i < 4 else "pending"))
        db.add_all([
            EventParticipant(event_id=event.id, user_id=cohost.id, role="cohost", status="accepted"),
            EventParticipant(event_id=event.id, user_id=artists[0].id, role="artist", status="accepted"),
        ])
        db.commit()
        yield db, engine, event, {"host": host.id, "cohost": cohost.id, "viewer": viewer.id,
                                  "artist0": artists[0].id, "guest": None}


def _count(engine, run):
    seen = []

    def count(*args, **kwargs):
        seen.append(1)

    sa_event.listen(engine, "before_cursor_execute", count)
    try:
        result = run()
    finally:
        sa_event.remove(engine, "before_cursor_execute", count)
    return result, len(seen)


@pytest.mark.parametrize("who", ["host", "cohost", "viewer", "artist0", "guest"])
def test_the_bill_is_the_same_in_a_fixed_number_of_queries(world, who, monkeypatch):
    db, engine, event, ids = world
    viewer_id = ids[who]
    editor = people_service.can_edit(db, event, viewer_id)

    db.expire_all()
    new, new_queries = _count(engine, lambda: events_controller._lineup(db, event, viewer_id, editor=editor))

    db.expire_all()
    monkeypatch.setattr(events_controller, "_load_bill", lambda db, entries: [])
    old, old_queries = _count(engine, lambda: events_controller._lineup(db, event, viewer_id, editor=editor))

    assert new == old
    # The event row (expired above), the bill, its pieces, their artists.
    assert new_queries == 4
    assert old_queries > new_queries + 4, f"one at a time was {old_queries}"


def test_who_sees_waiting_pieces_is_unchanged(world):
    db, _, event, ids = world
    shown = {who: len(events_controller._lineup(db, event, ids[who])) for who in ids}
    # Four approved for everyone; the waiting one for the host, a co-host and its own artist
    # (piece 4 is artist1's, so artist0 doesn't see it).
    assert shown == {"host": 5, "cohost": 5, "viewer": 4, "artist0": 4, "guest": 4}


@pytest.mark.parametrize("who", ["host", "cohost", "viewer", "guest"])
def test_people_with_the_edit_check_passed_in_are_the_same(world, who):
    db, engine, event, ids = world
    viewer_id = ids[who]
    editor = people_service.can_edit(db, event, viewer_id)  # also loads the event row
    asked, asked_queries = _count(engine, lambda: people_service.people_view(db, event, viewer_id))
    given, given_queries = _count(engine, lambda: people_service.people_view(db, event, viewer_id, editor=editor))
    assert given == asked
    assert given_queries == 1, "only the people themselves"
    if who in ("cohost", "viewer"):
        assert asked_queries == 2, "it used to ask whether they can edit twice; now once"


@pytest.fixture
def ticketed(world, monkeypatch):
    """The world's event with two ticket types: General on sale, Early closed."""
    db, engine, event, ids = world
    for model in (TicketType, TicketOrder, TicketOrderItem, Ticket, WaitlistEntry, WaitlistHold):
        model.__table__.create(engine)
    general = TicketType(id=uuid.uuid4(), event_id=event.id, name="General", price_cents=2000,
                         quantity=50, sort_order=1)
    early = TicketType(id=uuid.uuid4(), event_id=event.id, name="Early", price_cents=1500,
                       quantity=10, sort_order=0, closed_at=NOW - timedelta(days=1))
    db.add_all([general, early])
    db.commit()
    # SQLite gives dates back without a zone; the service's clock has to match.
    monkeypatch.setattr(waitlist_service, "_now", lambda: NOW.replace(tzinfo=None))
    return db, engine, event, ids, general


def _type_reads(engine, run):
    seen = []

    def count(conn, cursor, statement, *args):
        if "FROM event_ticket_types" in statement:
            seen.append(statement)

    sa_event.listen(engine, "before_cursor_execute", count)
    try:
        result = run()
    finally:
        sa_event.remove(engine, "before_cursor_execute", count)
    return result, len(seen)


@pytest.mark.parametrize("sold_out", [False, True])
@pytest.mark.parametrize("who", ["host", "viewer", "guest"])
def test_ticket_types_are_read_once_for_the_tickets_and_the_waitlist(ticketed, who, sold_out):
    """The detail's ticket fields and its waitlist each read the event's ticket types, the
    waitlist up to three times (whether it is open, whether it is sold out, whether the host
    has types). Now the detail reads them once and passes them on; the answer is the same."""
    db, engine, event, ids, general = ticketed
    if sold_out:
        general.quantity = 0
        db.commit()
    viewer_id = ids[who]

    def both(all_types=None):
        return (ticketing_service.event_ticket_fields(db, event, viewer_id, ticket_count=0, all_types=all_types),
                waitlist_service.view(db, event, viewer_id, all_types=all_types))

    db.expire_all()
    db.get(Event, event.id)
    old, old_reads = _type_reads(engine, lambda: (
        ticketing_service.event_ticket_fields(db, event, viewer_id, ticket_count=0),
        # The waitlist as it was: its own read for each check.
        waitlist_service.view(db, event, viewer_id),
    ))
    new, new_reads = _type_reads(engine, lambda: both(waitlist_service.event_types(db, event.id)))

    assert new == old
    assert new_reads == 1
    assert old_reads >= 2
    # Closed types only for the host; the waitlist opens when everything on sale is gone.
    names = [t["name"] for t in new[0]["ticketTypes"]]
    assert names == (["Early", "General"] if who == "host" else ["General"])
    assert (new[1] is not None and new[1]["open"]) == sold_out


def test_the_host_row_is_not_read_for_an_event_without_ticket_types(world):
    db, engine, event, ids = world
    TicketType.__table__.create(engine)
    db.expire_all()
    db.get(Event, event.id)
    _, reads = _count(engine, lambda: ticketing_service.event_ticket_fields(
        db, event, ids["host"], ticket_count=0, all_types=[]))
    assert reads == 0, "nothing to work out the host's share of"
