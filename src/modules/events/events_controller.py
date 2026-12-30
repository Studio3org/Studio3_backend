"""Events controller — the host's create flow, and the public event browse and detail."""
import uuid
from datetime import datetime, timezone
from typing import Optional

from flask import g, request
from sqlalchemy import func, select

from src.modules.catalog import piece_terms
from src.shared.config.database import SessionLocal
from src.shared.models.event import (
    EVENT_CANCELLED,
    EVENT_PUBLISHED,
    PIECE_FEATURED,
    ROLE_ARTIST,
    ROLE_COHOST,
    RSVP_GOING,
    Event,
    EventPiece,
    EventRsvp,
    EventSave,
)
from src.shared.models.piece import Piece
from src.shared.models.ticketing import (
    LIVE_TICKET_STATUSES,
    WAITLIST_IN_LINE,
    Ticket,
    TicketType,
    WaitlistEntry,
)
from src.shared.models.user import User
from src.shared.moderation.text_filter import ensure_clean_fields
from src.shared.utils.app_error import AppError
from src.shared.utils.logger import get_logger
from src.modules.admin import audit_service
from src.shared.models import audit
from src.modules.events import ticketing_service
from src.modules.events import (
    event_discovery,
    event_state,
    event_time,
    events_dao,
    lineup_service,
    rsvp_service,
)
from src.modules.pieces.pieces_dao import get_piece
from src.modules.user.user_dao import get_user_by_id

logger = get_logger(__name__)


# Event search (B23), as message search (B10).
SEARCH_MAX_LENGTH = 100


def _viewer_id() -> Optional[uuid.UUID]:
    user = getattr(g, "user", None)
    return uuid.UUID(user["id"]) if user else None


def _require_host(db, event_id: str) -> tuple[Event, uuid.UUID]:
    """Load an event the caller is allowed to edit.

    404 rather than 403 for someone else's event: whether a given id is a real draft is not
    information a stranger should be able to probe for.
    """
    viewer_id = _viewer_id()
    event = events_dao.get_event(db, _uuid(event_id, "event"))
    if not event or event.host_id != viewer_id:
        raise AppError("Event not found.", 404)
    return event, viewer_id


def _require_editor(db, event_id: str) -> tuple[Event, uuid.UUID]:
    """The host or an accepted co-host (spec: co-hosts "can edit the event and scan
    tickets"). Publishing, cancelling, rescheduling, deleting and the bill stay the host's."""
    from src.modules.events import people_service

    viewer_id = _viewer_id()
    event = events_dao.get_event(db, _uuid(event_id, "event"))
    if not event or not people_service.can_edit(db, event, viewer_id):
        raise AppError("Event not found.", 404)
    return event, viewer_id


def _uuid(raw: str, what: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except (ValueError, AttributeError, TypeError):
        raise AppError(f"Invalid {what} id.", 400) from None


def _parse_time(raw, field: str) -> datetime:
    if not raw:
        raise AppError(f"{field} is required.", 400)
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        raise AppError(f"{field} must be an ISO 8601 timestamp.", 400) from None
    # Naive input is read as UTC rather than rejected: the client sends UTC, and the event's
    # own local time is carried separately in `timezone` for display.
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# --- host: create and edit ------------------------------------------------------------------

# Event text guests read (App Store guideline 1.2: filtered before it is posted).
_TEXT_FIELDS = ("title", "description", "venueName", "address", "city", "faqs")


def create():
    body = request.get_json() or {}
    ensure_clean_fields(body, _TEXT_FIELDS)
    db = SessionLocal()
    try:
        host = get_user_by_id(db, _viewer_id())
        if host is None:
            raise AppError("User not found.", 404)
        event = events_dao.create_event(
            db, host,
            title=body.get("title"),
            starts_at=_parse_time(body.get("startsAt"), "startsAt"),
            ends_at=_parse_time(body.get("endsAt"), "endsAt"),
            description=body.get("description"),
            cover_media_url=body.get("coverMediaUrl"),
            category=body.get("category"),
            tz=body.get("timezone"),
            venue_name=body.get("venueName"),
            address=body.get("address"),
            latitude=body.get("latitude"),
            longitude=body.get("longitude"),
            capacity=body.get("capacity"),
            faqs=body.get("faqs"),
            city=body.get("city"),
        )
        changed = _apply_ticketing_fields(db, event, body)
        if "auctionEndsAt" in body:
            event.auction_ends_at = _auction_end(event, body.get("auctionEndsAt"))
            changed = True
        if changed:
            db.commit()
        return event_to_dict(db, event, viewer_id=host.id), 201
    finally:
        db.close()


def patch(event_id: str):
    body = request.get_json() or {}
    ensure_clean_fields(body, _TEXT_FIELDS)
    db = SessionLocal()
    try:
        event, viewer_id = _require_editor(db, event_id)
        if event.status in event_state.TERMINAL_STATUSES:
            raise AppError("This event can no longer be edited.", 409)

        # The pin (B49): checked as a pair, with what is stored for the half not sent.
        coordinates = None
        if "latitude" in body or "longitude" in body:
            coordinates = events_dao.validate_coordinates(
                body.get("latitude", event.latitude), body.get("longitude", event.longitude)
            )
        if "title" in body:
            event.title = events_dao.validate_title(body.get("title"))
        if "description" in body:
            event.description = (body.get("description") or "").strip() or None
        if "coverMediaUrl" in body:
            event.cover_media_url = body.get("coverMediaUrl")
        if "category" in body:
            event.category = events_dao.validate_category(body.get("category"))
        if "timezone" in body and body.get("timezone"):
            # Only a fallback: an event with a location keeps the location's zone (B28).
            from src.shared.config.timezones import zone_for

            located = zone_for(*(coordinates or (event.latitude, event.longitude)))
            event.timezone = located or body.get("timezone")
        if "venueName" in body:
            event.venue_name = (body.get("venueName") or "").strip() or None
        if "address" in body:
            event.address = (body.get("address") or "").strip() or None
        if "address" in body or "city" in body:
            # The town the app read from the place search (B52); else read from the address.
            event.city = events_dao.event_city(body.get("city"), event.address)
        if coordinates is not None:
            event.latitude, event.longitude = coordinates
            # The location decides the zone (B28); what the phone sent is only a fallback.
            from src.shared.config.timezones import zone_for

            event.timezone = zone_for(event.latitude, event.longitude) or event.timezone
        if "capacity" in body:
            event.capacity = events_dao.validate_capacity(db, event, body.get("capacity"))
            from src.modules.events import waitlist_service

            # B26: a full event with more places tells its savers.
            db.flush()
            waitlist_service.note_stock(db, event)
        if "faqs" in body:
            event.faqs = events_dao.validate_faqs(body.get("faqs"))
        _apply_ticketing_fields(db, event, body)

        if "startsAt" in body or "endsAt" in body:
            starts_at = (
                _parse_time(body["startsAt"], "startsAt") if "startsAt" in body
                else event.starts_at
            )
            ends_at = (
                _parse_time(body["endsAt"], "endsAt") if "endsAt" in body else event.ends_at
            )
            if event.status == EVENT_PUBLISHED:
                # A published event's auctions take their window from these times, and they
                # are already open with bids against them. Moving the clock under a running
                # auction is a product decision nobody has made, so it is refused rather
                # than half-applied.
                raise AppError(
                    "A published event's date can't be changed here. Use Reschedule, which "
                    "tells everyone with a ticket.",
                    409,
                )
            events_dao.validate_window(starts_at, ends_at)
            event.starts_at = starts_at
            event.ends_at = ends_at
        if "auctionEndsAt" in body:
            _set_auction_end(db, event, body.get("auctionEndsAt"))

        db.commit()
        return event_to_dict(db, event, viewer_id=viewer_id), 200
    finally:
        db.close()


def _auction_end(event: Event, raw) -> Optional[datetime]:
    """The host's bidding end (spec: "at the latest 30 minutes before the event ends (that is
    also the default)"). Null means the default."""
    from src.modules.bids.auction_dao import EVENT_CLOSE_BUFFER

    if raw in (None, ""):
        return None
    when = _parse_time(raw, "auctionEndsAt")
    if when > event.ends_at - EVENT_CLOSE_BUFFER:
        raise AppError("Bidding has to end at least 30 minutes before the event ends.", 400)
    if when <= event.starts_at:
        raise AppError("Bidding has to end after the event starts.", 400)
    return when


def _set_auction_end(db, event: Event, raw) -> None:
    """On a published event the running auctions move too — unless someone has bid, when
    the end is a promise to them."""
    from src.modules.bids import auction_dao
    from src.shared.models.bid import Bid
    from src.shared.models.event import PIECE_BID

    new_end = _auction_end(event, raw)
    if event.status == EVENT_PUBLISHED:
        for entry in db.query(EventPiece).filter_by(event_id=event.id, mode=PIECE_BID).all():
            auction = auction_dao.get_running_auction(db, entry.piece_id, lock=True)
            if auction is None:
                continue
            if db.execute(select(func.count(Bid.id)).where(Bid.auction_id == auction.id)).scalar_one():
                raise AppError("Bidding has started, so its end time can't change.", 409)
            event.auction_ends_at = new_end
            auction.closes_at = lineup_service.event_auction_close(event)
    event.auction_ends_at = new_end


def _apply_ticketing_fields(db, event: Event, body: dict) -> bool:
    """refundPolicy, ageLimit and visibility (ticketing spec; B28). Returns whether any was set.

    The refund policy is a promise to buyers, so it can't change once a paid ticket has sold:
    someone who bought under "up to 7 days before" keeps that."""
    from src.shared.models.event import AGE_LIMITS, REFUND_POLICIES, VISIBILITIES
    from src.shared.models.ticketing import ORDER_PAID, ORDER_PARTLY_REFUNDED, TicketOrder

    changed = False
    if "refundPolicy" in body:
        policy = str(body.get("refundPolicy") or "").strip().lower()
        if policy not in REFUND_POLICIES:
            raise AppError(f"refundPolicy must be one of: {', '.join(REFUND_POLICIES)}.", 400)
        if policy != event.refund_policy and event.id is not None:
            sold = db.execute(
                select(TicketOrder.id).where(
                    TicketOrder.event_id == event.id,
                    TicketOrder.status.in_((ORDER_PAID, ORDER_PARTLY_REFUNDED)),
                    TicketOrder.total_cents > 0,
                ).limit(1)
            ).first()
            if sold:
                raise AppError(
                    "Paid tickets have sold under the current refund policy, so it can't change.",
                    409,
                )
        event.refund_policy = policy
        changed = True
    if "ageLimit" in body:
        age = str(body.get("ageLimit") or "all").strip().lower()
        if age not in AGE_LIMITS:
            raise AppError(f"ageLimit must be one of: {', '.join(AGE_LIMITS)}.", 400)
        event.age_limit = age
        changed = True
    if "visibility" in body:
        visibility = str(body.get("visibility") or "").strip().lower()
        if visibility not in VISIBILITIES:
            raise AppError(f"visibility must be one of: {', '.join(VISIBILITIES)}.", 400)
        event.visibility = visibility
        changed = True
    return changed


def set_people(event_id: str):
    """Replace the cohost or artist list.

    Keyed on usernames rather than ids because that is what the app has: the people picker
    returns handles, the response returns handles, and profiles are addressed by handle.
    Taking ids here would force the client into a lookup round trip purely to satisfy this
    one endpoint.

    A role that is present is replaced wholesale; a role that is absent is left alone. Both
    matter: replacing is the only way to remove somebody from the one screen that exists,
    and leaving absent roles alone means setting artists does not silently clear cohosts.
    """
    body = request.get_json() or {}
    db = SessionLocal()
    try:
        event, viewer_id = _require_host(db, event_id)
        from src.modules.events import people_service

        invited: dict = {}
        for key, role in (("cohostUsernames", ROLE_COHOST), ("artistUsernames", ROLE_ARTIST)):
            if key not in body:
                continue
            handles = [
                str(h).lstrip("@").strip().lower()
                for h in (body.get(key) or [])
                if str(h).strip()
            ]
            found = {
                user.username.lower(): user.id
                for user in db.query(User).filter(
                    func.lower(User.username).in_(handles), User.hidden_at.is_(None)
                ).all()
            } if handles else {}
            missing = [h for h in handles if h not in found]
            if missing:
                raise AppError(f"No account found for @{missing[0]}.", 404)
            # Phase 5: new people are invited and appear once they accept (spec "Lineup").
            invited[role] = people_service.set_people(
                db, event, role=role, user_ids=[found[h] for h in handles]
            )
        db.commit()
        for role, user_ids in invited.items():
            people_service.notify_invited(db, event, role, user_ids)
        return event_to_dict(db, event, viewer_id=viewer_id), 200
    finally:
        db.close()


def publish(event_id: str):
    """Put the event out, and list everything on its bill.

    The two happen together and commit together. A published event whose lineup failed to
    list would be an event advertising work nobody can buy.
    """
    db = SessionLocal()
    try:
        event, viewer_id = _require_host(db, event_id)
        if event.status == EVENT_PUBLISHED:
            return event_to_dict(db, event, viewer_id=viewer_id), 200
        if event.ends_at <= datetime.now(timezone.utc):
            raise AppError("This event has already ended.", 409)

        event_state.transition_event(
            db, event, EVENT_PUBLISHED, allowed_from={"draft"},
            reason="host_published", commit=False,
        )
        event.published_at = datetime.now(timezone.utc)
        changes: list = []
        listed = lineup_service.publish_lineup(db, event, commit=False, changes=changes)
        db.commit()

        result = event_to_dict(db, event, viewer_id=viewer_id)
        result.update(listed)
        # The pieces' savers hear they are on sale or going to auction (B12).
        from src.modules.notifications import watchers

        for piece, before, auction in changes:
            if auction is None:
                watchers.after_listing_change(db, piece, before)
            else:
                watchers.auction_opened(db, piece, auction)
        return result, 200
    finally:
        db.close()


def cancel(event_id: str):
    """Call the event off, and take down everything it listed."""
    body = request.get_json(silent=True) or {}
    # The reason and the message go to every guest.
    ensure_clean_fields(body, ("reason", "message"))
    reason = (body.get("reason") or "").strip()[:200] or "Event cancelled"
    db = SessionLocal()
    try:
        event, viewer_id = _require_host(db, event_id)
        from src.modules.events import event_changes

        message = (body.get("message") or body.get("reason") or "").strip()[:500] or None
        event_state.transition_event(
            db, event, EVENT_CANCELLED, reason="host_cancelled", commit=False
        )
        event.cancellation_reason = reason
        undone = lineup_service.cancel_lineup(db, event, "event_cancelled", commit=False)
        # Tickets (Phase 4): every admission stops working, unpaid checkouts end, the waitlist
        # clears and the card fees are booked to the host — all in this transaction.
        tickets = event_changes.cancel_tickets(db, event, message)
        db.commit()

        # After the commit: the refunds (one background job per paid order) and telling every
        # guest and everyone on the waitlist, with the host's message.
        told = len(tickets["_notify"])
        event_changes.after_cancel(db, event, tickets)
        undone.update(tickets)

        # Cancelling takes down listings, refunds bidders and stands people up. Worth a
        # durable record of who did it and what it cost.
        audit_service.record(
            db, audit.AUDIT_EVENT_CANCELLED,
            actor=get_user_by_id(db, viewer_id),
            subject_type="event", subject_id=event.id,
            detail={**undone, "attendeesNotified": told},
            note=reason,
        )

        result = event_to_dict(db, event, viewer_id=viewer_id)
        result.update(undone)
        result["attendeesNotified"] = told
        return result, 200
    finally:
        db.close()


def delete_event(event_id: str):
    """Remove a hosted event outright.

    A draft is nobody's problem but the host's — it is deleted with nothing else to do. A
    published event has to be taken off first: its listings released, any auction cancelled
    and refunded, its attendees told the event isn't happening — the same work `cancel` does —
    before the row itself is removed, so nobody who RSVP'd or was bidding just finds it gone.

    Title and id are read into locals before the row is deleted: the session expires an
    object's attributes on commit, and re-reading one off a row that is no longer there is
    exactly the `event.title` access the audit call below would otherwise make.
    """
    db = SessionLocal()
    try:
        event, viewer_id = _require_host(db, event_id)
        from src.shared.models.ticketing import TicketOrder

        if db.execute(select(TicketOrder.id).where(TicketOrder.event_id == event.id).limit(1)).first():
            raise AppError(
                "This event has tickets, so it can't be deleted. Cancel it instead: everyone "
                "is refunded and told.", 409,
            )
        event_uuid = event.id
        event_title = event.title
        was_published = event.status == EVENT_PUBLISHED
        undone = {"cancelledAuctions": 0, "delisted": 0}
        told = 0

        if was_published:
            event_state.transition_event(
                db, event, EVENT_CANCELLED, reason="host_deleted", commit=False
            )
            event.cancellation_reason = "Event deleted by host"
            undone = lineup_service.cancel_lineup(db, event, "event_deleted", commit=False)
            db.commit()
            told = rsvp_service.notify_attendees(
                db, event,
                type="event_cancelled",
                title="Event cancelled",
                body=f'"{event_title}" has been removed by its host.',
            )

        events_dao.delete_event(db, event)

        audit_service.record(
            db, audit.AUDIT_EVENT_DELETED,
            actor=get_user_by_id(db, viewer_id),
            subject_type="event", subject_id=event_uuid,
            detail={**undone, "attendeesNotified": told, "wasPublished": was_published},
            note=f'"{event_title}" deleted by host',
        )

        return {"deleted": True}, 200
    finally:
        db.close()


# --- host: the bill ---------------------------------------------------------------------------

def add_lineup_piece(event_id: str):
    body = request.get_json() or {}
    db = SessionLocal()
    try:
        viewer_id = _viewer_id()
        event = events_dao.get_event(db, _uuid(event_id, "event"))
        if not event:
            raise AppError("Event not found.", 404)
        actor = get_user_by_id(db, viewer_id)
        if actor is None:
            raise AppError("User not found.", 404)

        piece = get_piece(db, _uuid(body.get("pieceId"), "piece"))
        if not piece:
            raise AppError("Piece not found.", 404)

        # The host (and accepted co-hosts) run the bill; an accepted artist may add their own
        # work to an event they are on.
        from src.modules.events import people_service

        is_editor = people_service.can_edit(db, event, viewer_id)
        is_billed = people_service.is_accepted(db, event.id, viewer_id, ROLE_ARTIST)
        if not is_editor and not (is_billed and piece.user_id == viewer_id):
            raise AppError("Event not found.", 404)

        entry = lineup_service.add_piece(
            db, event, piece, actor,
            mode=body.get("mode") or PIECE_FEATURED,
            price_cents=body.get("priceCents"),
            delivery_mode=body.get("deliveryMode"),
            sort_order=body.get("sortOrder") or 0,
        )
        if not entry.is_approved:
            _notify_piece_request(db, event, entry, piece, actor)
        return lineup_entry_to_dict(db, entry, viewer_id=viewer_id, full=True), 201
    finally:
        db.close()


def remove_lineup_piece(event_id: str, piece_id: str):
    db = SessionLocal()
    try:
        viewer_id = _viewer_id()
        event = events_dao.get_event(db, _uuid(event_id, "event"))
        if not event:
            raise AppError("Event not found.", 404)
        entry = db.query(EventPiece).filter_by(
            event_id=event.id, piece_id=_uuid(piece_id, "piece")
        ).one_or_none()
        if entry is None:
            raise AppError("That piece isn't on this bill.", 404)

        piece = db.get(Piece, entry.piece_id)
        # The host and co-hosts can take anything off the bill; an artist can withdraw their
        # own work.
        from src.modules.events import people_service

        if not people_service.can_edit(db, event, viewer_id) and (
                piece is None or piece.user_id != viewer_id):
            raise AppError("Event not found.", 404)

        lineup_service.remove_piece(db, event, entry)
        return {"removed": True}, 200
    finally:
        db.close()


def preview_piece_tagging(event_id: str, piece_id: str):
    """What adding this piece would end. Read-only, for the confirmation dialog."""
    db = SessionLocal()
    try:
        piece = get_piece(db, _uuid(piece_id, "piece"))
        if not piece:
            raise AppError("Piece not found.", 404)
        result = lineup_service.preview_tagging(db, piece)
        result["ownedByViewer"] = piece.user_id == _viewer_id()
        return result, 200
    finally:
        db.close()


# --- public: browse and detail ------------------------------------------------------------

def _filter_args() -> events_dao.EventFilter:
    """`?from=&to=` (ISO times, the viewer's zone in the offset), `?city=` and `?q=`
    (BACKEND_CHANGES B23). A date alone is midnight UTC."""
    def when(name):
        raw = (request.args.get(name) or "").strip()
        return _parse_time(raw, name) if raw else None

    start, end = when("from"), when("to")
    if start and end and end <= start:
        raise AppError("to must be after from.", 400)
    q = (request.args.get("q") or "").strip()
    if len(q) > SEARCH_MAX_LENGTH:
        raise AppError(f"Search is limited to {SEARCH_MAX_LENGTH} characters.", 400)
    return events_dao.EventFilter(start=start, end=end, city=request.args.get("city"), q=q)


def _location_args() -> tuple[Optional[float], Optional[float]]:
    """`?lat=&lng=`: where the viewer is, for Home (B47). Both or neither."""
    raw_lat, raw_lng = request.args.get("lat"), request.args.get("lng")
    if raw_lat is None and raw_lng is None:
        return None, None
    if raw_lat is None or raw_lng is None:
        raise AppError("lat and lng go together.", 400)
    try:
        lat, lng = float(raw_lat), float(raw_lng)
    except ValueError:
        raise AppError("lat and lng must be numbers.", 400) from None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise AppError("lat and lng are out of range.", 400)
    return lat, lng


def _home(db, viewer_id, *, where, limit: int) -> list[Event]:
    """Home (B47): everything coming up in the range, place and search, in the order that
    fits this viewer; nothing from an account blocked either way."""
    from src.modules.social import block_dao

    lat, lng = _location_args()
    return event_discovery.home_events(
        db, viewer_id, where=where, limit=limit, lat=lat, lng=lng,
        hidden=block_dao.blocked_user_ids(db, viewer_id),
    )


def browse():
    """The events tab: the team's Featured pick, Home (everything coming up, ranked for the
    viewer: B47), what's on today, from people you follow, and everything upcoming by date,
    narrowed by `?from=&to=&city=&q=` (B23). `?limit=` sizes Home and upcoming; `?lat=&lng=`
    is where the viewer is, for Home (else the location on their account)."""
    db = SessionLocal()
    try:
        viewer_id = _viewer_id()
        where = _filter_args()
        limit = _int_arg("limit", events_dao.DEFAULT_LIMIT)
        today = events_dao.list_today(db, where=where)
        upcoming = events_dao.list_upcoming(db, limit=limit, where=where)
        following = (
            events_dao.list_from_following(db, viewer_id, where=where) if viewer_id else []
        )
        featured = events_dao.featured(db, where=where)
        home = _home(db, viewer_id, where=where, limit=limit)
        # An event is in several sections; its card is built once, all of them together.
        unique = list({e.id: e for e in [*([featured] if featured else []), *home, *today,
                                         *following, *upcoming]}.values())
        cards = dict(zip((e.id for e in unique), event_cards(db, unique, viewer_id)))

        def card(e: Event) -> dict:
            return cards[e.id]

        return {
            "featured": card(featured) if featured else None,
            "home": [card(e) for e in home],
            "today": [card(e) for e in today],
            "following": [card(e) for e in following],
            "upcoming": [card(e) for e in upcoming],
            "categories": events_dao.category_summaries(db, where=where),
        }, 200
    finally:
        db.close()


def list_cities():
    """The Near me sheet's places (B23): cities with something coming up, with how many."""
    db = SessionLocal()
    try:
        return {"cities": events_dao.city_summaries(db)}, 200
    finally:
        db.close()


def list_events():
    db = SessionLocal()
    try:
        viewer_id = _viewer_id()
        category = request.args.get("category")
        scope = (request.args.get("scope") or "upcoming").lower()
        limit = _int_arg("limit", events_dao.DEFAULT_LIMIT)
        offset = _int_arg("offset", 0)
        # Range, place and search narrow the public scopes (B23); a person's own lists
        # (saved, hosting, going) are theirs whole.
        where = _filter_args()

        if scope == "saved":
            if viewer_id is None:
                raise AppError("Sign in to see your saved events.", 401)
            events = events_dao.list_saved(db, viewer_id, limit=limit, offset=offset)
        elif scope == "following":
            if viewer_id is None:
                raise AppError("Sign in to see events from people you follow.", 401)
            events = events_dao.list_from_following(db, viewer_id, limit=limit, where=where)
        elif scope == "hosting":
            if viewer_id is None:
                raise AppError("Sign in to see your events.", 401)
            # B41: their own events and the ones they co-host, each one theirs to edit (the
            # app reads isHost false with viewerCanEdit true as co-hosted).
            events = events_dao.list_hosting(db, viewer_id)
            return {"events": [{**card, "viewerCanEdit": True}
                               for card in event_cards(db, events, viewer_id)]}, 200
        elif scope == "going":
            if viewer_id is None:
                raise AppError("Sign in to see events you've registered for.", 401)
            events = events_dao.list_going(db, viewer_id, limit=limit)
        elif scope == "today":
            events = events_dao.list_today(db, limit=limit, where=where)
        elif scope == "home":
            # Home's See all (B47): the same order as the tab's Home section.
            events = _home(db, viewer_id, where=where, limit=limit)
        else:
            events = events_dao.list_upcoming(
                db, category=category, limit=limit, offset=offset, where=where
            )
        return {"events": event_cards(db, events, viewer_id)}, 200
    finally:
        db.close()


def get_detail(event_id: str):
    db = SessionLocal()
    try:
        viewer_id = _viewer_id()
        event = events_dao.get_event(db, _uuid(event_id, "event"))
        if not event:
            raise AppError("Event not found.", 404)
        # A draft is the host's private working copy — and visible to the people invited onto
        # it, who need to see what they're saying yes to.
        from src.modules.events import people_service

        if event.status == "draft" and not people_service.is_on_bill(db, event, viewer_id) \
                and event.host_id != viewer_id:
            raise AppError("Event not found.", 404)
        return event_to_dict(db, event, viewer_id=viewer_id), 200
    finally:
        db.close()


def set_saved(event_id: str):
    body = request.get_json() or {}
    saved = bool(body.get("saved", True))
    db = SessionLocal()
    try:
        viewer_id = _viewer_id()
        event = events_dao.get_event(db, _uuid(event_id, "event"))
        if not event:
            raise AppError("Event not found.", 404)
        events_dao.set_saved(db, event.id, viewer_id, saved)
        return {"saved": saved, "saveCount": events_dao.count_saves(db, event.id)}, 200
    finally:
        db.close()


def list_for_host(username: str):
    """`GET /api/users/<username>/events`: a host's events (B27). `?scope=upcoming` is the
    published ones still to come, soonest first; otherwise everything published, newest first,
    and the host's own drafts for the host. Hidden like the profile from someone blocked, and
    like the profile's grids on a private account the viewer doesn't follow."""
    from src.modules.auth.auth_dao import find_user_by_username
    from src.modules.social import block_dao, social_dao

    scope = (request.args.get("scope") or "").strip().lower()
    db = SessionLocal()
    try:
        host = find_user_by_username(db, username.lower())
        if host is None:
            raise AppError("User not found.", 404)
        viewer_id = _viewer_id()
        if viewer_id and block_dao.is_blocked_either_way(db, viewer_id, host.id):
            raise AppError("User not found.", 404)
        if not social_dao.can_view_content(db, host, viewer_id):
            raise AppError("This account is private.", 403)
        if scope == "upcoming":
            events = event_discovery.list_host_upcoming(
                db, host.id, limit=_int_arg("limit", event_discovery.HOST_UPCOMING_LIMIT)
            )
        else:
            events = events_dao.list_for_host(db, host.id, viewer_id=viewer_id)
        return {"events": event_cards(db, events, viewer_id)}, 200
    finally:
        db.close()


def upcoming_event_card(db, host_id: uuid.UUID, viewer_id: Optional[uuid.UUID]) -> Optional[dict]:
    """The profile's Upcoming show (B27): the host's soonest published event still to come."""
    event = event_discovery.upcoming_for_host(db, host_id)
    return event_card(db, event, viewer_id) if event else None


def set_rsvp(event_id: str):
    """Say you're coming, or take it back. Free; going also issues a free ticket."""
    body = request.get_json() or {}
    going = bool(body.get("going", True))
    db = SessionLocal()
    try:
        viewer_id = _viewer_id()
        user = get_user_by_id(db, viewer_id)
        if user is None:
            raise AppError("User not found.", 404)
        event = events_dao.get_event(db, _uuid(event_id, "event"))
        # A draft is 404 to anyone but its host, the same as reading one. Answering "this
        # event isn't open for RSVPs" would confirm the id belongs to a real unpublished
        # event, which is exactly what the 404 elsewhere exists to avoid.
        if not event or (event.status == "draft" and event.host_id != viewer_id):
            raise AppError("Event not found.", 404)

        # Since tickets, going issues a free ticket with a QR code and not going gives free
        # tickets back (ticketing spec: "Reserve creates the tickets right away").
        if going:
            ticketing_service.reserve(db, event, user)
        else:
            ticketing_service.release(db, event, user)
        return {
            "going": going,
            "rsvpCount": rsvp_service.going_count(db, event.id),
            "spotsLeft": rsvp_service.spots_left(db, event),
            "isFull": rsvp_service.is_full(db, event),
        }, 200
    finally:
        db.close()


def list_attendees(event_id: str):
    """Who is coming. Host-only: an attendee list is not public."""
    db = SessionLocal()
    try:
        event, _ = _require_editor(db, event_id)
        people = rsvp_service.list_attendees(db, event.id)
        return {
            "attendees": [_person(user) for user in people],
            "rsvpCount": len(people),
            "capacity": event.capacity,
            "spotsLeft": rsvp_service.spots_left(db, event),
        }, 200
    finally:
        db.close()


def qr_codes(event_id: str):
    """The links a host prints and puts beside each work in the room.

    Built server-side rather than assembled in the app, so the code on the wall and the code
    the app resolves can never be two different opinions about what a share URL looks like.

    The QR carries a **link, not a token**. It is navigation: scanning it opens the piece so
    somebody can bid from where they are standing. It admits nobody and proves nothing, which
    is what lets a visitor photograph it, send it to a friend, and have that work too.
    """
    db = SessionLocal()
    try:
        event, viewer_id = _require_editor(db, event_id)
        base = _share_base_url()
        entries = []
        for entry in lineup_service.list_lineup(db, event.id):
            piece = db.get(Piece, entry.piece_id)
            if piece is None:
                continue
            entries.append(qr_code_entry(entry, piece, db.get(User, piece.user_id), base))
        return {
            "eventId": str(event.id),
            "eventUrl": f"{base}/share/event/{event.id}",
            "pieces": entries,
        }, 200
    finally:
        db.close()


def qr_code_entry(entry, piece: Piece, artist: Optional[User], base: str) -> dict:
    """One work on the QR codes list: what the code links to, and what the printed label says
    beside it (testing fix #31, B51: year, medium and size; never the price, which can change
    during the event while a printed label can't)."""
    return {
        "pieceId": str(entry.piece_id),
        "title": piece.title,
        "mode": entry.mode,
        # For the host's list only (which piece is on sale or at auction); not on the label.
        "priceCents": entry.price_cents,
        "mediaUrl": piece.media_url,
        # A gallery card without the artist's name is missing the point of a gallery card.
        "artistName": artist.name if artist else None,
        "artistUsername": artist.username if artist else None,
        # The label's YEAR, MEDIUM and SIZE (B51), as the piece's own JSON has them.
        "yearCreated": piece.year_created,
        "medium": piece_terms.display_medium(piece.medium),
        "mediums": [m] if (m := piece_terms.display_medium(piece.medium)) else [],
        "dimensions": piece.dimensions,
        # What the QR encodes. The /share/ route renders a preview for anyone who opens it in
        # a browser and hands the app the deep link when it is installed.
        "url": f"{base}/share/piece/{entry.piece_id}",
    }


def _share_base_url() -> str:
    """The host that serves share links.

    BACKEND_URL rather than FRONTEND_URL: these links are served by this service, and during
    testing the production web domain is not pointed anywhere. Falling back to the request's
    own host keeps the codes working on whatever URL the app is actually reaching.
    """
    import os

    configured = (os.getenv("BACKEND_URL") or "").strip().rstrip("/")
    if configured:
        return configured
    return request.host_url.rstrip("/")


# --- serialization ---------------------------------------------------------------------------

def event_card(db, event: Event, viewer_id: Optional[uuid.UUID]) -> dict:
    """The compact shape every list renders. Deliberately cheap — no lineup, no participants."""
    return event_cards(db, [event], viewer_id)[0]


def event_cards(db, events, viewer_id: Optional[uuid.UUID]) -> list[dict]:
    """[event_card] for each of [events], in order, in a fixed number of queries.

    A card used to ask for itself: its host, paid tickets, the viewer's tickets, saved, the
    going count (three times when capped), the viewer's RSVP and waitlist place — 7 to 9
    queries a card, one after another, so the Events tab's ~50 cards were ~400 round trips
    (B54). Each of those is now one query for the whole list."""
    events = list(events)
    if not events:
        return []
    ids = list({e.id for e in events})
    hosts = {
        u.id: u
        for u in db.execute(select(User).where(User.id.in_({e.host_id for e in events}))).scalars()
    }
    paid = set(db.execute(
        select(TicketType.event_id).where(
            TicketType.event_id.in_(ids), TicketType.price_cents > 0, TicketType.closed_at.is_(None),
        ).distinct()
    ).scalars())
    going = dict(db.execute(
        select(EventRsvp.event_id, func.count(EventRsvp.id))
        .where(EventRsvp.event_id.in_(ids), EventRsvp.status == RSVP_GOING)
        .group_by(EventRsvp.event_id)
    ).all())
    tickets: dict = {}
    saved: set = set()
    viewer_going: set = set()
    in_line: set = set()
    if viewer_id is not None:
        tickets = dict(db.execute(
            select(Ticket.event_id, func.count(Ticket.id))
            .where(Ticket.event_id.in_(ids), Ticket.holder_id == viewer_id,
                   Ticket.status.in_(LIVE_TICKET_STATUSES))
            .group_by(Ticket.event_id)
        ).all())
        saved = set(db.execute(
            select(EventSave.event_id).where(EventSave.event_id.in_(ids), EventSave.user_id == viewer_id)
        ).scalars())
        viewer_going = set(db.execute(
            select(EventRsvp.event_id).where(
                EventRsvp.event_id.in_(ids), EventRsvp.user_id == viewer_id, EventRsvp.status == RSVP_GOING,
            )
        ).scalars())
        in_line = set(db.execute(
            select(WaitlistEntry.event_id).where(
                WaitlistEntry.event_id.in_(ids), WaitlistEntry.user_id == viewer_id,
                WaitlistEntry.status.in_(WAITLIST_IN_LINE),
            )
        ).scalars())

    cards = []
    for event in events:
        host = hosts.get(event.host_id)
        going_count = going.get(event.id, 0)
        spots_left = None if event.capacity is None else max(0, event.capacity - going_count)
        card = {
            "id": str(event.id),
            "title": event.title,
            "category": event.category,
            "status": event.status,
            "coverMediaUrl": event.cover_media_url,
            "startsAt": event.starts_at.isoformat() if event.starts_at else None,
            "endsAt": event.ends_at.isoformat() if event.ends_at else None,
            # When it went up, so the home feed places it among the posts by time.
            "publishedAt": (event.published_at or event.created_at).isoformat()
            if (event.published_at or event.created_at)
            else None,
            "timezone": event.timezone,
            # The zone's abbreviation and the offsets, so the apps show the event's own clock (B50).
            **event_time.zone_fields(event),
            "venueName": event.venue_name,
            "city": event.city,
            "featured": event.featured_at is not None,
            # True unless the event sells a paid ticket type; ticketCount is the viewer's own.
            "isFree": event.id not in paid,
            "ticketCount": tickets.get(event.id, 0),
            "ageLimit": event.age_limit,
            "hostUsername": host.username if host else None,
            "hostName": host.name if host else None,
            "hostAvatarUrl": host.image if host else None,
            "saved": event.id in saved,
            "capacity": event.capacity,
            "rsvpCount": going_count,
            "spotsLeft": spots_left,
            "isFull": spots_left is not None and spots_left <= 0,
            "viewerIsGoing": event.id in viewer_going,
            "isHost": event.host_id == viewer_id,
            "rescheduledAt": event.rescheduled_at.isoformat() if event.rescheduled_at else None,
        }
        # Your events shows a waitlist place (B22); left out for everyone not in line.
        if event.id in in_line and viewer_id != event.host_id:
            from src.modules.events import waitlist_service

            card["waitlist"] = waitlist_service.view(db, event, viewer_id)
        cards.append(card)
    return cards


def event_to_dict(db, event: Event, viewer_id: Optional[uuid.UUID]) -> dict:
    from src.modules.events import people_service

    base = event_card(db, event, viewer_id)
    # Asked once here (a query for anyone but the host); the people and the bill both need it.
    editor = people_service.can_edit(db, event, viewer_id)
    # Every ticket type, closed ones too, read once: the ticket fields and the waitlist both
    # need them (they were read up to four times).
    from src.modules.events import waitlist_service

    all_types = waitlist_service.event_types(db, event.id)
    base.update({
        "description": event.description,
        "address": event.address,
        "latitude": event.latitude,
        "longitude": event.longitude,
        "publishedAt": event.published_at.isoformat() if event.published_at else None,
        "cancellationReason": event.cancellation_reason,
        "saveCount": events_dao.count_saves(db, event.id),
        # Accepted people only; `invites` (everyone, with status) for those who can edit.
        **people_service.people_view(db, event, viewer_id, editor=editor),
        "lineup": _lineup(db, event, viewer_id, editor=editor),
        "auctionEndsAt": lineup_service.event_auction_close(event).isoformat(),
        "faqs": [
            {"question": f.get("question") or "", "answer": f.get("answer") or ""}
            for f in (event.faqs or [])
            if isinstance(f, dict)
        ],
        # Ticketing (B22): the types on sale (all of them, with sales figures, for the host),
        # whether any cost money, and how many the viewer holds. `waitlist` is added below
        # when there is one (B22: left out otherwise).
        # The viewer's ticket count is already on the card.
        **ticketing_service.event_ticket_fields(db, event, viewer_id, ticket_count=base["ticketCount"],
                                                all_types=all_types),
        "refundPolicy": event.refund_policy,
        "refundPolicyText": ticketing_service.refund_policy_line(event),
        "refundableUntil": _refundable_until(event),
        "visibility": event.visibility,
        "rescheduleMessage": event.reschedule_message,
    })
    waitlist = waitlist_service.view(db, event, viewer_id, all_types=all_types)
    if waitlist is not None:
        base["waitlist"] = waitlist
    if viewer_id is not None:
        base.update(_host_follow(db, event, viewer_id))
        # `EvCancelled`: a ticket holder's refund on a cancelled event; left out otherwise.
        if event.status == EVENT_CANCELLED:
            from src.modules.events import event_changes

            cancellation = event_changes.viewer_cancellation(db, event, viewer_id)
            if cancellation is not None:
                base["viewerCancellation"] = cancellation
    return base


def _refundable_until(event: Event) -> Optional[str]:
    from src.modules.events import ticket_refunds

    until = ticket_refunds.refundable_until(event)
    return until.isoformat() if until else None


def _lineup(db, event: Event, viewer_id, editor: Optional[bool] = None) -> list:
    """Approved pieces for everyone (spec: a piece is "hidden from the event page until
    approved"); waiting and declined ones too for the host and co-hosts, and an artist sees
    their own requests."""
    from src.modules.events import people_service

    if editor is None:
        editor = people_service.can_edit(db, event, viewer_id)
    entries = lineup_service.list_lineup(db, event.id)
    # Held here so the session keeps them while the loop's `db.get` calls find them.
    loaded = _load_bill(db, entries)  # noqa: F841
    out = []
    for entry in entries:
        if entry.is_approved:
            out.append(lineup_entry_to_dict(db, entry, viewer_id=viewer_id, full=editor))
            continue
        piece = db.get(Piece, entry.piece_id)
        if editor or (piece is not None and piece.user_id == viewer_id):
            out.append(lineup_entry_to_dict(db, entry, viewer_id=viewer_id, full=True))
    return out


def _load_bill(db, entries) -> list:
    """Every piece on the bill and its artist, in two queries for the whole bill.

    `lineup_entry_to_dict` reads each with `db.get`, which finds rows already in the session
    without asking. Without this it was two queries a piece, one after another. The rows are
    returned so the caller holds them: the session keeps only weak references."""
    piece_ids = {entry.piece_id for entry in entries}
    if not piece_ids:
        return []
    pieces = list(db.execute(select(Piece).where(Piece.id.in_(piece_ids))).scalars())
    artist_ids = {piece.user_id for piece in pieces}
    artists = list(db.execute(select(User).where(User.id.in_(artist_ids))).scalars()) if artist_ids else []
    return [*pieces, *artists]


def _host_follow(db, event: Event, viewer_id: uuid.UUID) -> dict:
    """Whether the signed-in viewer follows the host, or has asked to (B24): the same answer
    `POST /api/users/<username>/follow` gives, so the page needn't fetch the host's profile."""
    from src.modules.social import social_dao

    if event.host_id == viewer_id:
        return {"hostIsFollowing": False, "hostFollowRequested": False}
    row = social_dao.get_follow(db, viewer_id, event.host_id)
    return {
        "hostIsFollowing": row is not None and row.status == "accepted",
        "hostFollowRequested": row is not None and row.status == "pending",
    }


def lineup_entry_to_dict(db, entry: EventPiece, viewer_id: Optional[uuid.UUID] = None,
                         full: bool = False) -> dict:
    """One work on the bill.

    A `bid` entry carries its live auction state — what it is at, how many bids, whether the
    viewer leads — because the screen people look at in the room is the event, not each piece
    in turn. Without it the lineup could only show a starting price, which stops being true
    the moment somebody bids and makes the room's own screen the least current thing in it.
    """
    from src.modules.bids import auction_dao, bid_dao
    from src.shared.models.event import PIECE_BID

    piece = db.get(Piece, entry.piece_id)
    artist = db.get(User, piece.user_id) if piece else None
    result = {
        "id": str(entry.id),
        "pieceId": str(entry.piece_id),
        "mode": entry.mode,
        "priceCents": entry.price_cents,
        "deliveryMode": entry.delivery_mode,
        "sortOrder": entry.sort_order,
        "title": piece.title if piece else None,
        "mediaUrl": piece.media_url if piece else None,
        "artistUsername": artist.username if artist else None,
        "artistName": artist.name if artist else None,
        "pieceStatus": piece.status if piece else None,
        # The piece's own facts (B51), so the host's printed QR label can say YEAR, MEDIUM
        # and SIZE for a saved event without fetching each piece.
        "yearCreated": piece.year_created if piece else None,
        "medium": piece_terms.display_medium(piece.medium) if piece else None,
        "mediums": [m] if piece and (m := piece_terms.display_medium(piece.medium)) else [],
        "dimensions": piece.dimensions if piece else None,
    }
    if full or entry.approval_status != "approved":
        # The host's view (spec: "Waiting for [artist]" / "Approved by"), and the artist's own.
        result.update({
            "approvalStatus": entry.approval_status,
            "listingEnded": entry.listing_ended,
            "respondedAt": entry.responded_at.isoformat() if entry.responded_at else None,
        })

    if entry.mode == PIECE_BID and piece is not None:
        auction = auction_dao.get_running_auction(db, piece.id) or (
            auction_dao.get_settling_auction(db, piece.id)
        )
        if auction is not None:
            result["auction"] = bid_dao.bid_summary(db, auction, viewer_id=viewer_id)
    return result


def _viewer_going(db, event_id, viewer_id) -> bool:
    rsvp = rsvp_service.viewer_rsvp(db, event_id, viewer_id)
    return rsvp is not None and rsvp.status == "going"


def _person(user: User) -> dict:
    return {
        "username": user.username,
        "name": user.name,
        "avatarUrl": user.image,
    }


def _int_arg(name: str, default: int) -> int:
    raw = request.args.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        raise AppError(f"{name} must be a number.", 400) from None


# --- ticketing (B22) --------------------------------------------------------------------------

def _published_or_host(db, event_id: str) -> Event:
    """An event the viewer may buy from or read tickets of: published, or their own draft."""
    viewer_id = _viewer_id()
    event = events_dao.get_event(db, _uuid(event_id, "event"))
    if not event or (event.status == "draft" and event.host_id != viewer_id):
        raise AppError("Event not found.", 404)
    return event


def list_ticket_types(event_id: str):
    db = SessionLocal()
    try:
        event = _published_or_host(db, event_id)
        return {"ticketTypes": ticketing_service.event_ticket_fields(
            db, event, _viewer_id())["ticketTypes"]}, 200
    finally:
        db.close()


def _host_types_response(db, event: Event, viewer_id) -> dict:
    return {"ticketTypes": ticketing_service.event_ticket_fields(db, event, viewer_id)["ticketTypes"]}


def create_ticket_type(event_id: str):
    db = SessionLocal()
    try:
        event, viewer_id = _require_editor(db, event_id)
        if event.status in event_state.TERMINAL_STATUSES:
            raise AppError("This event can no longer be edited.", 409)
        created = ticketing_service.create_type(db, event, request.get_json() or {})
        data = _host_types_response(db, event, viewer_id)
        data["id"] = str(created.id)
        return data, 201
    finally:
        db.close()


def update_ticket_type(event_id: str, type_id: str):
    db = SessionLocal()
    try:
        event, viewer_id = _require_editor(db, event_id)
        if event.status in event_state.TERMINAL_STATUSES:
            raise AppError("This event can no longer be edited.", 409)
        ticketing_service.update_type(db, event, _uuid(type_id, "ticket type"),
                                      request.get_json() or {})
        return _host_types_response(db, event, viewer_id), 200
    finally:
        db.close()


def delete_ticket_type(event_id: str, type_id: str):
    db = SessionLocal()
    try:
        event, viewer_id = _require_editor(db, event_id)
        outcome = ticketing_service.remove_type(db, event, _uuid(type_id, "ticket type"))
        data = _host_types_response(db, event, viewer_id)
        data["result"] = outcome
        return data, 200
    finally:
        db.close()


def quote_tickets(event_id: str):
    body = request.get_json() or {}
    db = SessionLocal()
    try:
        event = _published_or_host(db, event_id)
        return ticketing_service.quote(db, event, body.get("items"), _viewer_id()), 200
    finally:
        db.close()


def place_ticket_order(event_id: str):
    body = request.get_json() or {}
    db = SessionLocal()
    try:
        event = _published_or_host(db, event_id)
        buyer = get_user_by_id(db, _viewer_id())
        if buyer is None:
            raise AppError("User not found.", 404)
        result = ticketing_service.place_order(db, event, buyer, body.get("items"), body.get("email"))
        return result, 201
    finally:
        db.close()


def get_ticket_order(event_id: str, order_id: str):
    """For the checkout screen to read after Stripe returns: `paid` once the webhook issued
    the tickets."""
    from src.shared.models.ticketing import TicketOrder

    db = SessionLocal()
    try:
        order = db.get(TicketOrder, _uuid(order_id, "order"))
        if not order or str(order.event_id) != event_id or order.buyer_id != _viewer_id():
            raise AppError("Order not found.", 404)
        return ticketing_service.order_to_dict(db, order), 200
    finally:
        db.close()


def my_tickets():
    raw = request.args.get("eventId")
    db = SessionLocal()
    try:
        event_id = _uuid(raw, "event") if raw else None
        return {"tickets": ticketing_service.my_tickets(db, _viewer_id(), event_id)}, 200
    finally:
        db.close()


def wallet_pass(event_id: str, order_id: str):
    """B25: Google returns {"saveUrl"}; Apple (default) returns the .pkpass / .pkpasses bytes.
    Returns (data, status, binary) where binary is set for Apple."""
    from src.modules.wallet import wallet_service
    from src.shared.models.ticketing import TicketOrder

    platform = (request.args.get("platform") or "apple").strip().lower()
    if platform not in ("apple", "google"):
        raise AppError("platform must be apple or google.", 400)
    raw_ticket = request.args.get("ticketId")
    db = SessionLocal()
    try:
        order = db.get(TicketOrder, _uuid(order_id, "order"))
        if not order or str(order.event_id) != event_id or order.buyer_id != _viewer_id():
            raise AppError("Order not found.", 404)
        result = wallet_service.order_passes(
            db, order, platform=platform,
            ticket_id=_uuid(raw_ticket, "ticket") if raw_ticket else None,
        )
        return result
    finally:
        db.close()


# --- Phase 4: refunds, reschedule, cancel preview -----------------------------------------------

def refund_ticket_order(event_id: str, order_id: str):
    """The buyer's refund, inside the event's window. `{"ticketIds": [...]}` for some of the
    order's tickets; all of the unused ones without it."""
    from src.modules.events import ticket_refunds
    from src.shared.models.refund import ROLE_BUYER
    from src.shared.models.ticketing import TicketOrder

    body = request.get_json(silent=True) or {}
    db = SessionLocal()
    try:
        order = db.get(TicketOrder, _uuid(order_id, "order"))
        if not order or str(order.event_id) != event_id or order.buyer_id != _viewer_id():
            raise AppError("Order not found.", 404)
    finally:
        db.close()
    result = ticket_refunds.refund_tickets(
        order.id, actor_id=_viewer_id(), role=ROLE_BUYER, ticket_ids=body.get("ticketIds"),
        reason="Refunded by the buyer.",
    )
    db = SessionLocal()
    try:
        order = db.get(TicketOrder, order.id)
        data = ticketing_service.order_to_dict(db, order)
        data["refund"] = result
        return data, 200
    finally:
        db.close()


def reschedule(event_id: str):
    from src.modules.events import event_changes

    body = request.get_json(silent=True) or {}
    # The message goes to everyone with a ticket.
    ensure_clean_fields(body, ("message",))
    db = SessionLocal()
    try:
        event, viewer_id = _require_host(db, event_id)
        locked = events_dao.get_event_for_update(db, event.id)
        outcome = event_changes.reschedule(
            db, locked, _parse_time(body.get("startsAt"), "startsAt"),
            _parse_time(body.get("endsAt"), "endsAt"), body.get("message"),
        )
        db.commit()
        event_changes.after_reschedule(db, locked)
        result = event_to_dict(db, locked, viewer_id=viewer_id)
        result.update(outcome)
        return result, 200
    finally:
        db.close()


def cancel_preview(event_id: str):
    from src.modules.events import event_changes

    db = SessionLocal()
    try:
        event, _ = _require_host(db, event_id)
        return event_changes.cancel_preview(db, event), 200
    finally:
        db.close()


# --- Phase 4: the waitlist (the app's existing calls, event_service.dart) -------------------------

def _buyer_and_event(db, event_id: str):
    viewer = get_user_by_id(db, _viewer_id())
    if viewer is None:
        raise AppError("User not found.", 404)
    return viewer, _published_or_host(db, event_id)


def join_waitlist(event_id: str):
    from src.modules.events import waitlist_service

    body = request.get_json(silent=True) or {}
    db = SessionLocal()
    try:
        viewer, event = _buyer_and_event(db, event_id)
        return waitlist_service.join(db, event, viewer, body.get("items")), 200
    finally:
        db.close()


def leave_waitlist(event_id: str):
    from src.modules.events import waitlist_service

    db = SessionLocal()
    try:
        viewer, event = _buyer_and_event(db, event_id)
        waitlist_service.leave(db, event, viewer)
        return {"left": True}, 200
    finally:
        db.close()


def release_waitlist_hold(event_id: str):
    from src.modules.events import waitlist_service

    db = SessionLocal()
    try:
        viewer, event = _buyer_and_event(db, event_id)
        return waitlist_service.release_hold(db, event, viewer), 200
    finally:
        db.close()


# --- Phase 4: check-in at the door ---------------------------------------------------------------

def _scanner_event(db, event_id: str) -> Event:
    from src.modules.events import checkin_service

    event = events_dao.get_event(db, _uuid(event_id, "event"))
    if event is None:
        raise AppError("Event not found.", 404)
    checkin_service.require_scanner(db, event, _viewer_id())
    return event


def check_in(event_id: str, code: str):
    from src.modules.events import checkin_service

    body = request.get_json(silent=True) or {}
    db = SessionLocal()
    try:
        event = _scanner_event(db, event_id)
        result = checkin_service.check_in(
            db, event, _viewer_id(), code, checkin_service._scan_time(body.get("scannedAt")),
        )
        db.commit()
        result.update(checkin_service.counts(db, event.id))
        return result, 200
    finally:
        db.close()


def check_in_sync(event_id: str):
    from src.modules.events import checkin_service

    body = request.get_json(silent=True) or {}
    db = SessionLocal()
    try:
        event = _scanner_event(db, event_id)
        results = checkin_service.sync(db, event, _viewer_id(), body.get("scans"))
        db.commit()
        return {"results": results, **checkin_service.counts(db, event.id)}, 200
    finally:
        db.close()


def guest_list(event_id: str):
    from src.modules.events import checkin_service

    db = SessionLocal()
    try:
        event = _scanner_event(db, event_id)
        return checkin_service.guests(db, event, request.args.get("q") or "",
                                      _int_arg("limit", 200)), 200
    finally:
        db.close()


def check_in_manifest(event_id: str):
    from src.modules.events import checkin_service

    db = SessionLocal()
    try:
        event = _scanner_event(db, event_id)
        return checkin_service.manifest(db, event), 200
    finally:
        db.close()


# --- Phase 5: invites and piece requests -------------------------------------------------------

def _notify_piece_request(db, event: Event, entry: EventPiece, piece: Piece, actor: User) -> None:
    """Spec: "Piece request (host tagged your piece) — the artist — Email" (and a push). It
    says how the piece will be shown, the delivery, the price, and whether approving ends its
    current listing."""
    from src.modules.notifications import notifications_dao
    from src.shared.notification.email_service import send_email
    from src.shared.templates.event_emails import simple_event_email

    how = {"featured": "shown", "sale": "for sale", "bid": "auctioned"}.get(entry.mode, entry.mode)
    ends = lineup_service.preview_tagging(db, piece)
    line = f"{actor.name or '@' + actor.username} wants \"{piece.title}\" {how} at {event.title}."
    details = []
    if entry.price_cents:
        details.append(f"Price: ${entry.price_cents / 100:,.2f} (you can change it).")
    if entry.delivery_mode:
        details.append("Delivery: pickup at the event." if entry.delivery_mode == "pickup"
                       else "Delivery: ships after the event.")
    if entry.is_selling and (ends["endsAuction"] or ends["endsFixedListing"]):
        details.append("Approving ends its current " + ("auction (bidders are told it was withdrawn)."
                                                        if ends["endsAuction"] else "listing."))
    try:
        notifications_dao.create_and_push(
            db, user_id=piece.user_id, type="event_piece_request", actor_id=actor.id,
            target_type="event", target_id=event.id, title="Piece request", body=line,
            payload={"pieceId": str(piece.id), "mode": entry.mode, "priceCents": entry.price_cents,
                     "deliveryMode": entry.delivery_mode, **ends},
        )
    except Exception:  # noqa: BLE001
        logger.exception("Piece request notification failed for piece %s", piece.id)
    artist = db.get(User, piece.user_id)
    if artist is not None and artist.email:
        send_email(artist.email, f"Piece request: {event.title}",
                   simple_event_email(event, "Piece request", [line, *details,
                                      "Open Studio 3 to approve or decline."]))


def respond_to_invite(event_id: str, accept: bool):
    from src.modules.events import people_service

    body = request.get_json(silent=True) or {}
    db = SessionLocal()
    try:
        user = get_user_by_id(db, _viewer_id())
        event = events_dao.get_event(db, _uuid(event_id, "event"))
        if user is None or event is None:
            raise AppError("Event not found.", 404)
        result = people_service.respond(db, event, user, accept=accept, role=body.get("role"))
        data = event_to_dict(db, event, viewer_id=user.id)
        data["invite"] = result
        return data, 200
    finally:
        db.close()


def respond_to_piece(event_id: str, piece_id: str, approve: bool):
    body = request.get_json(silent=True) or {}
    db = SessionLocal()
    try:
        artist = get_user_by_id(db, _viewer_id())
        event = events_dao.get_event_for_update(db, _uuid(event_id, "event"))
        if artist is None or event is None:
            raise AppError("Event not found.", 404)
        entry = db.query(EventPiece).filter_by(event_id=event.id,
                                               piece_id=_uuid(piece_id, "piece")).with_for_update().one_or_none()
        if entry is None:
            raise AppError("Piece request not found.", 404)
        lineup_service.respond(db, event, entry, artist, approve=approve,
                               price_cents=body.get("priceCents"))
        db.commit()
        _tell_host_piece(db, event, entry, artist, approve)
        return lineup_entry_to_dict(db, entry, viewer_id=artist.id, full=True), 200
    finally:
        db.close()


def _tell_host_piece(db, event: Event, entry: EventPiece, artist: User, approved: bool) -> None:
    """Spec: "Request accepted or declined — Host"."""
    from src.modules.notifications import notifications_dao

    piece = db.get(Piece, entry.piece_id)
    verb = "approved" if approved else "declined"
    try:
        notifications_dao.create_and_push(
            db, user_id=event.host_id, type="event_piece_response", actor_id=artist.id,
            target_type="event", target_id=event.id, title=event.title,
            body=f"{artist.name or '@' + artist.username} {verb} \"{piece.title if piece else 'a piece'}\".",
            payload={"pieceId": str(entry.piece_id), "approved": approved},
        )
    except Exception:  # noqa: BLE001
        logger.exception("Piece response notification failed for event %s", event.id)


def my_event_invites():
    from src.modules.events import people_service

    db = SessionLocal()
    try:
        viewer_id = _viewer_id()
        rows = people_service.pending_invites(db, viewer_id)
        cards = event_cards(db, [event for _, event in rows], viewer_id)
        return {"invites": [
            {"role": row.role, "invitedAt": row.invited_at.isoformat() if row.invited_at else None,
             "event": card}
            for (row, _), card in zip(rows, cards)
        ]}, 200
    finally:
        db.close()


def my_piece_requests():
    """Pieces of mine that hosts want at their events, waiting for my answer."""
    db = SessionLocal()
    try:
        viewer_id = _viewer_id()
        rows = db.execute(
            select(EventPiece, Event).join(Event, Event.id == EventPiece.event_id)
            .join(Piece, Piece.id == EventPiece.piece_id)
            .where(Piece.user_id == viewer_id, EventPiece.approval_status == "waiting",
                   Event.status.in_(("draft", "published")))
            .order_by(EventPiece.created_at)
        ).all()
        return {"requests": [
            {**lineup_entry_to_dict(db, entry, viewer_id=viewer_id, full=True),
             "preview": lineup_service.preview_tagging(db, db.get(Piece, entry.piece_id)),
             "event": card}
            for (entry, _), card in zip(rows, event_cards(db, [event for _, event in rows], viewer_id))
        ]}, 200
    finally:
        db.close()
