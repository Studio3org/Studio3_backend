"""Events outside the Events tab (BACKEND_CHANGES B27): the one event card in the home feed,
Explore's Upcoming shows, and a host's upcoming show on their profile; and the Events tab's
Home order (B47).

Every query here starts from what a public listing may show — published and not yet ended —
so a draft, a cancelled event or one that is over can never reach a feed, a shelf or a
profile.
"""
import math
import uuid
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.modules.pieces import piece_state
from src.shared.models.event import (
    APPROVAL_APPROVED,
    EVENT_PUBLISHED,
    INVITE_ACCEPTED,
    SELLING_MODES,
    VISIBILITY_PUBLIC,
    Event,
    EventParticipant,
    EventPiece,
)
from src.shared.models.piece import Piece
from src.shared.models.social import Follow, Save
from src.shared.models.user import User

# The home feed's event: one starting in the next two weeks (`NoteMain`, `HandoffBrowse`).
FEED_WINDOW = timedelta(days=14)
# How many of the soonest events the feed picks among.
FEED_CANDIDATES = 50
# "Near the viewer": within this distance of the location on their account.
NEAR_KM = 80.0
# Where the event goes in a feed page: after the third item (`NoteMain`).
FEED_SLOT = 3

# Explore's Upcoming shows: the soonest shows with work on their bill, and up to this many of
# each one's pieces (the shelf is the pieces; its subtitle is the show).
SHOWS_LIMIT = 5
SHOW_PIECES = 12

HOST_UPCOMING_LIMIT = 20


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _upcoming(now: datetime):
    # Link-only events never reach feeds, Explore or profiles (B28).
    return select(Event).where(
        Event.status == EVENT_PUBLISHED, Event.ends_at > now, Event.visibility == VISIBILITY_PUBLIC
    )


# --- profiles -----------------------------------------------------------------------------------

def list_host_upcoming(
    db: Session, host_id: uuid.UUID, *, limit: int = HOST_UPCOMING_LIMIT
) -> list[Event]:
    """A host's published events that haven't ended, soonest first."""
    return list(
        db.execute(
            _upcoming(_now())
            .where(Event.host_id == host_id)
            .order_by(Event.starts_at.asc(), Event.id.asc())
            .limit(max(1, min(limit, 50)))
        ).scalars()
    )


def upcoming_for_host(db: Session, host_id: uuid.UUID) -> Optional[Event]:
    """The profile's Upcoming show: the host's soonest published event still to come."""
    found = list_host_upcoming(db, host_id, limit=1)
    return found[0] if found else None


# --- the home feed ------------------------------------------------------------------------------

def distance_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance (haversine)."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def rank_feed_events(
    events: Iterable[Event],
    *,
    followed: set,
    viewer_lat: Optional[float] = None,
    viewer_lng: Optional[float] = None,
) -> list[Event]:
    """Events by how well they fit the viewer's feed: a host they follow first, then one near
    the location on their account, then the rest; soonest first within each."""
    def near(e: Event) -> bool:
        if None in (viewer_lat, viewer_lng, e.latitude, e.longitude):
            return False
        return distance_km(viewer_lat, viewer_lng, e.latitude, e.longitude) <= NEAR_KM

    def key(e: Event):
        group = 0 if e.host_id in followed else (1 if near(e) else 2)
        return (group, e.starts_at, str(e.id))

    return sorted(events, key=key)


def feed_slot(item_times: list, posted_at: Optional[datetime] = None) -> int:
    """Where the event goes in a page of items posted at `item_times` (newest first): by when
    it was posted, like everything else in the feed (23 Dec 2026), so a new event is on top.
    Without a posted time, after the third item (or at the end of a shorter page). -1 for an
    empty page (an event alone is not a feed)."""
    count = len(item_times)
    if count <= 0:
        return -1
    if posted_at is None:
        return min(FEED_SLOT, count)

    def utc(t: datetime) -> datetime:
        # A time without a zone is UTC (how the server stores them).
        return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)

    at = utc(posted_at)
    return sum(1 for t in item_times if t is not None and utc(t) > at)


def posted_at(event: Event) -> Optional[datetime]:
    """When an event went up: published, or made (an event published before the time was
    kept)."""
    return getattr(event, "published_at", None) or getattr(event, "created_at", None)


def feed_event(
    db: Session, viewer_id: Optional[uuid.UUID], *, hidden: Optional[set] = None
) -> Optional[Event]:
    """The one event for this viewer's feed: starting within two weeks and not over, from a
    host they haven't blocked (or been blocked by)."""
    now = _now()
    stmt = _upcoming(now).where(Event.starts_at < now + FEED_WINDOW)
    if hidden:
        stmt = stmt.where(Event.host_id.notin_(hidden))
    candidates = list(
        db.execute(stmt.order_by(Event.starts_at.asc()).limit(FEED_CANDIDATES)).scalars()
    )
    if not candidates:
        return None
    followed: set = set()
    lat = lng = None
    if viewer_id is not None:
        followed = set(
            db.execute(
                select(Follow.following_id).where(
                    Follow.follower_id == viewer_id, Follow.status == "accepted"
                )
            ).scalars()
        )
        viewer = db.get(User, viewer_id)
        if viewer is not None:
            lat, lng = viewer.latitude, viewer.longitude
    return rank_feed_events(candidates, followed=followed, viewer_lat=lat, viewer_lng=lng)[0]


# Every upcoming event the home feed shows (28 Dec 2026: all of them, not one), up to this many.
FEED_EVENTS_LIMIT = 100


def feed_events(
    db: Session, viewer_id: Optional[uuid.UUID], *, hidden: Optional[set] = None
) -> list[Event]:
    """Every upcoming public event for the viewer's home feed, best fit first: a host they
    follow, then one near them, then the rest, soonest first within each. Hosts they blocked
    (or who blocked them) are left out."""
    now = _now()
    stmt = _upcoming(now)
    if hidden:
        stmt = stmt.where(Event.host_id.notin_(hidden))
    events = list(
        db.execute(stmt.order_by(Event.starts_at.asc()).limit(FEED_EVENTS_LIMIT)).scalars()
    )
    if not events:
        return []
    followed: set = set()
    lat = lng = None
    if viewer_id is not None:
        followed = set(
            db.execute(
                select(Follow.following_id).where(
                    Follow.follower_id == viewer_id, Follow.status == "accepted"
                )
            ).scalars()
        )
        viewer = db.get(User, viewer_id)
        if viewer is not None:
            lat, lng = viewer.latitude, viewer.longitude
    return rank_feed_events(events, followed=followed, viewer_lat=lat, viewer_lng=lng)


# --- Explore ------------------------------------------------------------------------------------

def upcoming_shows(
    db: Session, *, hidden: Optional[set] = None, limit: int = SHOWS_LIMIT
) -> list[tuple[Event, list[dict]]]:
    """The soonest published shows still to come that have work on their bill, each with up to
    `SHOW_PIECES` of its pieces in bill order. Shows whose bill is empty are left out: the
    shelf is the pieces."""
    now = _now()
    with_work = select(EventPiece.event_id)
    stmt = _upcoming(now).where(Event.id.in_(with_work))
    if hidden:
        stmt = stmt.where(Event.host_id.notin_(hidden))
    events = list(
        db.execute(stmt.order_by(Event.starts_at.asc(), Event.id.asc()).limit(limit)).scalars()
    )
    shows = []
    for event in events:
        rows = db.execute(
            select(EventPiece, Piece, User)
            .join(Piece, Piece.id == EventPiece.piece_id)
            .join(User, User.id == Piece.user_id)
            .where(
                EventPiece.event_id == event.id,
                Piece.deleted_at.is_(None),
                Piece.status.in_(piece_state.PUBLIC_STATUSES),
            )
            .order_by(EventPiece.sort_order.asc(), EventPiece.created_at.asc())
            .limit(SHOW_PIECES)
        ).all()
        pieces = [
            {
                "pieceId": str(piece.id),
                "title": piece.title,
                "mediaUrl": piece.media_url,
                "mode": entry.mode,
                "priceCents": entry.price_cents,
                "artistUsername": artist.username,
                "artistName": artist.name,
            }
            for entry, piece, artist in rows
            if not hidden or artist.id not in hidden
        ]
        if pieces:
            shows.append((event, pieces))
    return shows


# --- the Events tab's Home (BACKEND_CHANGES B47) --------------------------------------------------
#
# The tab opens on Home (testing fix #21): everything coming up, in the order that fits this
# viewer. What counts, strongest first (each outranks all the weaker ones together):
#   - someone they follow is on it: the host, a co-host or artist in the lineup, or an artist
#     with work on its bill (`followed or featured artists`);
#   - it shows a medium they saved: picked at sign-up or on a piece they saved, against the
#     mediums of the work on its bill and of its artists' profiles;
#   - it fits what brought them ("What brings you", B44): collectors, sales and auctions (an
#     auction, market or pop-up, or work for sale or bid on its bill); artists, openings and
#     community (exhibitions, gallery walks, studio visits, workshops, talks, demos);
#   - it is near them (within NEAR_KM).
# Ties, soonest first. With nothing to go on (signed out, or none of the above), by day, then
# nearest, then soonest. Blocked accounts' events never show.

W_FOLLOWED = 8
W_MEDIUM = 4
W_ROLE = 2
W_NEAR = 1

# How many of the soonest upcoming events Home ranks.
HOME_CANDIDATES = 200
# Saved pieces looked at for mediums, newest first.
SAVED_LOOKBACK = 50

SALES_CATEGORIES = frozenset({"auction", "market", "popup"})
COMMUNITY_CATEGORIES = frozenset(
    {"exhibition", "gallery_walk", "studio_visit", "workshop", "talks_panels", "demos_performances"}
)


def _medium_keys(mediums) -> set:
    """Mediums compared in lower case, each as the lists name it (an old piece's "oil" and a
    new one's "Painting" are the same medium); anything unlisted as it is."""
    from src.modules.catalog import piece_terms

    return {
        (piece_terms.display_medium(m) or "").lower()
        for m in mediums if isinstance(m, str) and m.strip()
    }


class HomeSignals:
    """What Home knows about the viewer."""

    def __init__(self, followed=(), mediums=(), roles=(), lat=None, lng=None):
        self.followed = set(followed)
        self.mediums = _medium_keys(mediums)
        self.roles = {r for r in roles if r in ("collector", "artist")}
        self.lat, self.lng = lat, lng

    @property
    def has_history(self) -> bool:
        return bool(self.followed or self.mediums or self.roles)

    @property
    def located(self) -> bool:
        return self.lat is not None and self.lng is not None


class EventFacts:
    """What Home knows about one event: who is on it, its mediums, whether it sells."""

    def __init__(self, people=(), mediums=(), selling=False):
        self.people = set(people)
        self.mediums = _medium_keys(mediums)
        self.selling = selling


def _distance_to(event: Event, signals: HomeSignals) -> Optional[float]:
    if not signals.located or event.latitude is None or event.longitude is None:
        return None
    return distance_km(signals.lat, signals.lng, event.latitude, event.longitude)


def _local_day(event: Event):
    """The day the event starts on where it happens (its own zone), else in UTC."""
    starts = event.starts_at
    zone = getattr(event, "timezone", None)
    if zone:
        try:
            from zoneinfo import ZoneInfo

            return starts.astimezone(ZoneInfo(zone)).date()
        except Exception:  # an unknown zone name: UTC
            pass
    return starts.astimezone(timezone.utc).date()


def home_score(event: Event, facts: EventFacts, signals: HomeSignals) -> int:
    score = 0
    if signals.followed and (facts.people & signals.followed):
        score += W_FOLLOWED
    if signals.mediums and (facts.mediums & signals.mediums):
        score += W_MEDIUM
    category = (event.category or "").lower()
    if "collector" in signals.roles and (facts.selling or category in SALES_CATEGORIES):
        score += W_ROLE
    elif "artist" in signals.roles and category in COMMUNITY_CATEGORIES:
        score += W_ROLE
    distance = _distance_to(event, signals)
    if distance is not None and distance <= NEAR_KM:
        score += W_NEAR
    return score


def rank_home_events(events: Iterable[Event], facts: dict, signals: HomeSignals) -> list[Event]:
    """Home's order (see above). [facts] by event id; a missing one counts as nothing known."""
    events = list(events)
    if not signals.has_history:
        def by_date(e: Event):
            d = _distance_to(e, signals)
            return (_local_day(e), math.inf if d is None else d, e.starts_at, str(e.id))

        return sorted(events, key=by_date)

    def by_fit(e: Event):
        return (-home_score(e, facts.get(e.id) or EventFacts(), signals), e.starts_at, str(e.id))

    return sorted(events, key=by_fit)


def home_signals(
    db: Session, viewer_id: Optional[uuid.UUID], *, lat=None, lng=None
) -> HomeSignals:
    """The viewer's follows, saved mediums and "What brings you" answers. The location is the
    one the app sent, else the one on their account."""
    if viewer_id is None:
        return HomeSignals(lat=lat, lng=lng)
    viewer = db.get(User, viewer_id)
    if viewer is None:
        return HomeSignals(lat=lat, lng=lng)
    followed = db.execute(
        select(Follow.following_id).where(
            Follow.follower_id == viewer_id, Follow.status == "accepted"
        )
    ).scalars().all()
    mediums = list((viewer.taste_preferences or {}).get("mediums") or [])
    saved = select(Save.target_id).where(
        Save.user_id == viewer_id, Save.target_type == "piece"
    ).order_by(Save.created_at.desc()).limit(SAVED_LOOKBACK)
    for medium, more in db.execute(
        select(Piece.medium, Piece.mediums).where(Piece.id.in_(saved))
    ).all():
        mediums.append(medium)
        mediums.extend(more or [])
    roles = viewer.roles if isinstance(viewer.roles, list) else [viewer.role]
    if lat is None or lng is None:
        lat, lng = viewer.latitude, viewer.longitude
    return HomeSignals(followed=followed, mediums=mediums, roles=roles or [], lat=lat, lng=lng)


def home_facts(db: Session, events: list[Event]) -> dict:
    """Facts for [events], in four queries whatever their number."""
    ids = [e.id for e in events]
    if not ids:
        return {}
    people = {e.id: {e.host_id} for e in events}
    for event_id, user_id in db.execute(
        select(EventParticipant.event_id, EventParticipant.user_id).where(
            EventParticipant.event_id.in_(ids), EventParticipant.status == INVITE_ACCEPTED
        )
    ).all():
        people[event_id].add(user_id)
    mediums: dict = {i: set() for i in ids}
    selling: set = set()
    for event_id, mode, ended, artist_id, medium, more in db.execute(
        select(
            EventPiece.event_id, EventPiece.mode, EventPiece.listing_ended,
            Piece.user_id, Piece.medium, Piece.mediums,
        )
        .join(Piece, Piece.id == EventPiece.piece_id)
        .where(
            EventPiece.event_id.in_(ids),
            EventPiece.approval_status == APPROVAL_APPROVED,
            Piece.deleted_at.is_(None),
            Piece.status.in_(piece_state.PUBLIC_STATUSES),
        )
    ).all():
        people[event_id].add(artist_id)
        mediums[event_id].update([medium, *(more or [])])
        if mode in SELLING_MODES and not ended:
            selling.add(event_id)
    everyone = set().union(*people.values())
    profile_mediums = dict(
        db.execute(select(User.id, User.profile_mediums).where(User.id.in_(everyone))).all()
    )
    for event_id, who in people.items():
        for user_id in who:
            found = profile_mediums.get(user_id)
            if isinstance(found, list):
                mediums[event_id].update(found)
    return {
        i: EventFacts(people=people[i], mediums=mediums[i], selling=i in selling) for i in ids
    }


def home_events(
    db: Session,
    viewer_id: Optional[uuid.UUID],
    *,
    where=None,
    limit: int = 20,
    lat=None,
    lng=None,
    hidden: Optional[set] = None,
) -> list[Event]:
    """Home for this viewer: the soonest HOME_CANDIDATES upcoming events in the asked range,
    place and search ([where], an `events_dao.EventFilter`), ranked, first [limit]."""
    stmt = _upcoming(_now())
    if where is not None:
        stmt = where.apply(stmt)
    if hidden:
        stmt = stmt.where(Event.host_id.notin_(hidden))
    candidates = list(
        db.execute(
            stmt.order_by(Event.starts_at.asc(), Event.id.asc()).limit(HOME_CANDIDATES)
        ).scalars()
    )
    if not candidates:
        return []
    signals = home_signals(db, viewer_id, lat=lat, lng=lng)
    facts = home_facts(db, candidates) if signals.has_history else {}
    return rank_home_events(candidates, facts, signals)[: max(1, min(limit, 50))]
