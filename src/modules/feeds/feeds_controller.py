"""Feed endpoints."""
import base64
import uuid
from datetime import datetime, timezone
from typing import Optional

from flask import request, g

from sqlalchemy import func, select, tuple_

from src.shared.config.database import SessionLocal
from src.shared.models.social import Follow
from src.shared.models.piece import Piece
from src.shared.models.post import Post
from src.shared.models.user import User
from src.modules.feeds import feed_extras, feed_rank, ranking
from src.modules.pieces.pieces_dao import batch_list_piece_media, piece_to_dict
from src.modules.posts.posts_dao import post_to_dict
from src.modules.user.user_dao import get_user_by_id
from src.modules.social import social_dao, block_dao

from src.modules.pieces import piece_state

DEFAULT_LIMIT = 20
MAX_LIMIT = 50

# Live work plus sold/reserved/auction_won so home can show Available vs Collected.
# Read from piece_state rather than restated here: the two lists drifted, and `auction_won`
# being absent meant a piece silently vanished from every feed the moment its auction closed.
_FEED_PIECE_STATUSES = piece_state.PUBLIC_STATUSES


def _encode_cursor(created_at, item_id) -> str:
    raw = f"{created_at.isoformat()}|{item_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str):
    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode()
        # A For You cursor from when it was ranked ("r<rank>|<time>|<id>", before 23 Dec
        # 2026): the rank is dropped, so a feed already scrolled into goes on from there.
        if raw.startswith("r") and raw.count("|") == 2:
            raw = raw.split("|", 1)[1]
        ts_str, id_str = raw.split("|", 1)
        return datetime.fromisoformat(ts_str), uuid.UUID(id_str)
    except Exception:
        return None


def _fetch_page(db, piece_query, post_query, limit: int, cursor_tuple):
    if cursor_tuple:
        cursor_ts, cursor_id = cursor_tuple
        if piece_query is not None:
            piece_query = piece_query.where(tuple_(Piece.created_at, Piece.id) < tuple_(cursor_ts, cursor_id))
        if post_query is not None:
            post_query = post_query.where(tuple_(Post.created_at, Post.id) < tuple_(cursor_ts, cursor_id))
    pieces = []
    if piece_query is not None:
        pieces = list(
            db.execute(piece_query.order_by(Piece.created_at.desc(), Piece.id.desc()).limit(limit)).scalars().all()
        )
    posts = []
    if post_query is not None:
        posts = list(
            db.execute(post_query.order_by(Post.created_at.desc(), Post.id.desc()).limit(limit)).scalars().all()
        )
    return pieces, posts


def _enrich_items(db, pieces, posts, viewer_id: Optional[uuid.UUID]):
    from src.modules.posts import post_extras

    piece_ids = [p.id for p in pieces]
    post_ids = [p.id for p in posts]
    piece_like_counts = social_dao.batch_like_counts(db, "piece", piece_ids)
    post_like_counts = social_dao.batch_like_counts(db, "post", post_ids)
    piece_comment_counts = social_dao.batch_comment_counts(db, "piece", piece_ids)
    post_comment_counts = social_dao.batch_comment_counts(db, "post", post_ids)
    liked_pieces = social_dao.batch_user_likes(db, "piece", piece_ids, viewer_id)
    liked_posts = social_dao.batch_user_likes(db, "post", post_ids, viewer_id)
    saved_pieces = social_dao.batch_user_saves(db, "piece", piece_ids, viewer_id)
    saved_posts = social_dao.batch_user_saves(db, "post", post_ids, viewer_id)

    author_ids = {p.user_id for p in pieces} | {p.user_id for p in posts}
    authors = {}
    if author_ids:
        authors = {u.id: u for u in db.execute(select(User).where(User.id.in_(author_ids))).scalars()}
    following_authors = social_dao.batch_accepted_following(db, viewer_id, list(author_ids))
    # Every photo of each piece, cover first, and the series it is in (BACKEND_CHANGES B29).
    media = batch_list_piece_media(db, piece_ids)
    series = feed_extras.series_for_pieces(db, piece_ids)

    def _author_block(user_id):
        author = authors.get(user_id)
        if not author:
            return None
        return {
            "username": author.username,
            "name": author.name,
            "profilePhotoUrl": author.image,
            "isFollowing": user_id in following_authors,
        }

    items = []
    piece_dicts = []
    for p in pieces:
        d = piece_to_dict(p, media=media.get(p.id, []))
        piece_dicts.append((p, d))
        d["type"] = "piece"
        if p.id in series:
            d["series"] = series[p.id]
        d["author"] = _author_block(p.user_id)
        d["likeCount"] = piece_like_counts.get(p.id, 0)
        d["commentCount"] = piece_comment_counts.get(p.id, 0)
        d["isLiked"] = p.id in liked_pieces
        d["isSaved"] = p.id in saved_pieces
        items.append((p.created_at, p.id, d))
    post_dicts = []
    for p in posts:
        d = post_to_dict(p)
        post_dicts.append((p, d))
        d["type"] = "post"
        d["author"] = _author_block(p.user_id)
        post_extras.set_like_count(d, p.user_id, viewer_id, post_like_counts.get(p.id, 0))
        d["commentCount"] = post_comment_counts.get(p.id, 0)
        d["isLiked"] = p.id in liked_posts
        d["isSaved"] = p.id in saved_posts
        items.append((p.created_at, p.id, d))
    # Scenes carry their save count and linked pieces (BACKEND_CHANGES B33).

    post_extras.add_to(db, post_dicts, viewer_id)
    # Auction pieces carry their bid, bid count and end time (BACKEND_CHANGES B21).
    from src.modules.bids import auction_list_fields

    auction_list_fields.add_to(db, piece_dicts)

    items.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return items


def _wants_events() -> bool:
    """`?include=events`: the app can show an event item (B27). Asked for, because an older app
    reads any item it doesn't know as a piece and would draw an empty tile."""
    return "events" in {p.strip() for p in (request.args.get("include") or "").split(",")}


def _add_feed_event(db, result: dict, viewer_id: Optional[uuid.UUID], hidden: set):
    """One `{"type": "event", "event": <card>}` on the first page (B27), placed by when it was
    posted among the newest-first items: starting in the next two weeks, a followed host's
    first, then one near the viewer."""
    if request.args.get("cursor") or not _wants_events():
        return
    from src.modules.events import event_discovery
    from src.modules.events.events_controller import event_card

    if not result["items"]:
        return
    event = event_discovery.feed_event(db, viewer_id, hidden=hidden)
    if event is None:
        return
    times = [_parse_time(item.get("createdAt")) for item in result["items"]]
    at = event_discovery.feed_slot(times, event_discovery.posted_at(event))
    if at >= 0:
        # Never first: the feed opens on a piece or a Scene (28 Dec 2026).
        at = max(1, at)
        result["items"].insert(at, {"type": "event", "event": event_card(db, event, viewer_id)})


def _parse_time(raw) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(raw) if raw else None
    except (TypeError, ValueError):
        return None


def _upcoming_shows(db, viewer_id: Optional[uuid.UUID], hidden: set) -> list:
    """Explore's Upcoming shows (B27): event cards, soonest first, each with `pieces` from its
    bill."""
    from src.modules.events import event_discovery
    from src.modules.events.events_controller import event_cards

    shows = event_discovery.upcoming_shows(db, hidden=hidden)
    cards = event_cards(db, [event for event, _ in shows], viewer_id)
    return [{**card, "pieces": pieces} for card, (_, pieces) in zip(cards, shows)]


def _paginated_response(db, piece_query, post_query, viewer_id: Optional[uuid.UUID]):
    hidden = block_dao.blocked_user_ids(db, viewer_id)
    if hidden:
        if piece_query is not None:
            piece_query = piece_query.where(Piece.user_id.notin_(hidden))
        if post_query is not None:
            post_query = post_query.where(Post.user_id.notin_(hidden))
    limit = min(int(request.args.get("limit", DEFAULT_LIMIT)), MAX_LIMIT)
    cursor = request.args.get("cursor")
    cursor_tuple = _decode_cursor(cursor) if cursor else None
    pieces, posts = _fetch_page(db, piece_query, post_query, limit + 1, cursor_tuple)
    merged = _enrich_items(db, pieces, posts, viewer_id)
    page = merged[:limit]
    next_cursor = _encode_cursor(page[-1][0], page[-1][1]) if len(merged) > limit and page else None
    result = {"items": [d for _, _, d in page], "nextCursor": next_cursor}
    _add_feed_event(db, result, viewer_id, hidden)
    return result


def _ranked_events(db, viewer_id: Optional[uuid.UUID], hidden: set) -> list[str]:
    """Every upcoming public event for the home feed, best fit first: a host the viewer
    follows, then one near them, then the soonest."""
    from src.modules.events import event_discovery

    return [str(e.id) for e in event_discovery.feed_events(db, viewer_id, hidden=hidden)]


def _event_cards_by_id(db, ids: list[str], viewer_id: Optional[uuid.UUID]) -> dict:
    """Cards for the events still showing (one cancelled or over since the feed was ranked
    is left out)."""
    if not ids:
        return {}
    from src.modules.events import event_discovery
    from src.modules.events.events_controller import event_cards
    from src.shared.models.event import Event

    wanted = [uuid.UUID(i) for i in ids]
    events = list(
        db.execute(
            event_discovery._upcoming(event_discovery._now()).where(Event.id.in_(wanted))
        ).scalars()
    )
    cards = event_cards(db, events, viewer_id)
    return {str(e.id): card for e, card in zip(events, cards)}


def _ranked_response(
    db,
    feed: str,
    piece_query,
    post_query,
    viewer_id: Optional[uuid.UUID],
    *,
    weights: ranking.Weights,
    pin_own: bool = False,
    with_events: bool = False,
):
    """A ranked feed page (ranking.py): the first page ranks the newest posts for this viewer
    under a new seed; the cursor carries the seed and how far in, so the scroll keeps one order.
    Past the ranked pool, the older posts follow newest first (an ordinary time cursor). Events
    go after every fifth post, never first."""
    hidden = block_dao.blocked_user_ids(db, viewer_id)
    if hidden:
        if piece_query is not None:
            piece_query = piece_query.where(Piece.user_id.notin_(hidden))
        if post_query is not None:
            post_query = post_query.where(Post.user_id.notin_(hidden))
    limit = max(1, min(int(request.args.get("limit", DEFAULT_LIMIT)), MAX_LIMIT))
    cursor = request.args.get("cursor")
    seed, offset = feed_rank.new_seed(), 0
    if cursor:
        ranked_cursor = feed_rank.decode_cursor(cursor)
        if ranked_cursor is None:
            # A time cursor: past the ranked pool, or from an app on the old order.
            return _paginated_response(db, piece_query, post_query, viewer_id)
        seed, offset = ranked_cursor

    session = feed_rank.load_session(feed, seed, viewer_id) if cursor else None
    if session is None:
        now = datetime.now(timezone.utc)
        candidates, cutoff = feed_rank.pool(db, piece_query, post_query)
        # "Seen" counts only when a scroll starts, so its pages keep one order.
        viewer = feed_rank.viewer_signals(db, viewer_id, with_seen=not cursor)
        ordered = ranking.rank(
            candidates, viewer, now=now, seed=seed, weights=weights, pin_own=pin_own
        )
        session = {
            "items": [[c.kind, c.id] for c in ordered],
            "events": _ranked_events(db, viewer_id, hidden) if with_events else [],
            "cutoff": [cutoff[0].isoformat(), str(cutoff[1])] if cutoff else None,
        }
        feed_rank.save_session(feed, seed, viewer_id, session)

    keys = session["items"][offset: offset + limit]
    piece_ids = [uuid.UUID(i) for k, i in keys if k == "piece"]
    post_ids = [uuid.UUID(i) for k, i in keys if k == "post"]
    pieces = (
        list(db.execute(piece_query.where(Piece.id.in_(piece_ids))).scalars())
        if piece_ids and piece_query is not None else []
    )
    posts = (
        list(db.execute(post_query.where(Post.id.in_(post_ids))).scalars())
        if post_ids and post_query is not None else []
    )
    enriched = {
        f"{d['type']}:{item_id}": d for _, item_id, d in _enrich_items(db, pieces, posts, viewer_id)
    }
    page_keys = [f"{k}:{i}" for k, i in keys]

    # Events after every fifth post of the whole feed; the ones left over after the last post.
    total = len(session["items"])
    spots = ranking.event_positions(total, len(session["events"]))
    on_page = [
        (spot, event_id) for spot, event_id in zip(spots, session["events"])
        if offset < spot <= offset + len(keys)
    ]
    cards = _event_cards_by_id(db, [e for _, e in on_page], viewer_id) if on_page else {}
    items = ranking.interleave(
        offset,
        page_keys,
        enriched,
        [(spot, {"type": "event", "event": cards[e]}) for spot, e in on_page if e in cards],
    )

    end = offset + limit
    if end < total:
        next_cursor = feed_rank.encode_cursor(seed, end)
    elif session.get("cutoff"):
        ts, item_id = session["cutoff"]
        next_cursor = _encode_cursor(datetime.fromisoformat(ts), uuid.UUID(item_id))
    else:
        next_cursor = None
    feed_rank.mark_seen(viewer_id, [f"{k}:{i}" for k, i in keys])
    # Reloads the first page in this same order (back from a piece: counts change, the order
    # doesn't). A fresh first page, without it, is ranked anew.
    return {
        "items": items,
        "nextCursor": next_cursor,
        "refreshCursor": feed_rank.encode_cursor(seed, 0),
    }


def following_feed():
    db = SessionLocal()
    try:
        me = get_user_by_id(db, uuid.UUID(g.user["id"]))
        following_ids = list(
            db.execute(
                select(Follow.following_id).where(
                    Follow.follower_id == me.id, Follow.status == "accepted"
                )
            ).scalars().all()
        )
        following_ids.append(me.id)
        piece_query = select(Piece).where(
            Piece.user_id.in_(following_ids),
            Piece.deleted_at.is_(None),
            Piece.status.in_(_FEED_PIECE_STATUSES),
        )
        post_query = select(Post).where(
            Post.user_id.in_(following_ids), Post.deleted_at.is_(None), Post.status == "live"
        )
        return _paginated_response(db, piece_query, post_query, me.id), 200
    finally:
        db.close()


def explore_feed(shows: bool = True):
    """Explore: discovery, ranked Instagram-style (ranking.EXPLORE): work from artists the
    viewer doesn't follow yet comes first, matched to the mediums and styles they like and
    save, by saves and recent engagement, a little different on every visit. The viewer's own
    work isn't here. `?medium=` ranks within one medium (`video` for video Scenes)."""
    medium = request.args.get("medium")
    viewer_id = uuid.UUID(g.user["id"]) if getattr(g, "user", None) else None
    db = SessionLocal()
    try:
        piece_query = select(Piece).where(
            Piece.deleted_at.is_(None),
            Piece.status.in_(_FEED_PIECE_STATUSES),
        )
        post_query = select(Post).where(Post.deleted_at.is_(None), Post.status == "live")
        if viewer_id is not None:
            piece_query = piece_query.where(Piece.user_id != viewer_id)
            post_query = post_query.where(Post.user_id != viewer_id)

        if medium == "video":
            piece_query = None
            post_query = post_query.where(Post.media_type.in_(("video", "reel", "reels")))
        elif medium:
            from src.modules.catalog import piece_terms

            post_query = None
            # Pieces saved before the lists (23 Dec 2026) carry the old app's ids ("oil"):
            # they show as Painting, so they are found as Painting.
            piece_query = piece_query.where(
                func.lower(Piece.medium).in_(piece_terms.stored_medium_keys(medium) or {medium})
            )

        result = _ranked_response(
            db, f"explore:{medium or 'all'}", piece_query, post_query, viewer_id,
            weights=ranking.EXPLORE,
        )
        # Explore's Upcoming shows ride on the first page of the whole grid (B27).
        if shows and not medium and not request.args.get("cursor"):
            result["upcomingShows"] = _upcoming_shows(
                db, viewer_id, block_dao.blocked_user_ids(db, viewer_id)
            )
        return result, 200
    finally:
        db.close()


def for_you_feed():
    """For You, the home feed, ranked Instagram-style (ranking.HOME, the user's call on 28 Dec
    2026; it was newest first from 23 Dec): every live piece and Scene, ordered by how fresh it
    is, how much it is liked, saved and commented on, how close the viewer is to the artist and
    how well it fits their taste, mixed so one artist or kind doesn't run on, and a little
    different on every visit (what was seen drops, close scores trade places). The viewer's own
    post from the last hour is first. Every upcoming event goes after every fifth post, never
    first (`?include=events`). `?available=1` keeps only pieces that can be collected now.

    Open to signed-out guests too (App Store guideline 5.1.1(v): browsing isn't an account
    feature)."""
    viewer_id = uuid.UUID(g.user["id"]) if getattr(g, "user", None) else None
    available = feed_extras.wants_available(request.args.get("available"))
    db = SessionLocal()
    try:
        piece_query = select(Piece).where(
            Piece.deleted_at.is_(None), Piece.status.in_(_FEED_PIECE_STATUSES)
        )
        post_query = None
        if available:
            piece_query = feed_extras.available_only(piece_query)
        else:
            post_query = select(Post).where(Post.deleted_at.is_(None), Post.status == "live")
        result = _ranked_response(
            db, "home:available" if available else "home", piece_query, post_query, viewer_id,
            weights=ranking.HOME, pin_own=True, with_events=not available and _wants_events(),
        )
        # Kept for apps that read it.
        result["stub"] = False
        return result, 200
    finally:
        db.close()
