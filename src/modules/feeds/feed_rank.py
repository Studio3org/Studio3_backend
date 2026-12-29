"""The database side of the ranked feeds (ranking.py has the scoring).

- `pool`: the newest posts a feed ranks among, with their like, comment and save counts.
- `viewer_signals`: who the viewer follows, whose work they engage with, and their taste.
- Sessions: one scroll through a feed is ranked once. The order is kept in Redis under a seed
  that rides in the cursor (`R|<seed>|<offset>`), so the next page carries on from the same
  order even as likes change. Without Redis the order is rebuilt from the seed (the jitter is
  seeded, so it comes out the same unless what was seen changed).
- Seen: what each page showed is kept for a few days, so the next visit opens on new work.

Redis being down never fails a feed: it is ranked without "seen" and without a stored order.
"""
from __future__ import annotations

import base64
import json
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from src.modules.feeds import ranking
from src.modules.social import social_dao
from src.shared.models.chat import Conversation
from src.shared.models.piece import Piece
from src.shared.models.post import Post
from src.shared.models.social import Comment, Follow, Like, Save
from src.shared.models.user import User

log = logging.getLogger(__name__)

# How many of the newest posts a feed ranks among; older ones follow newest first.
POOL = 500
SESSION_TTL = int(timedelta(hours=2).total_seconds())
SEEN_TTL = int(timedelta(days=3).total_seconds())
SEEN_MAX = 2000
# The viewer's engagement counted for closeness and taste.
SIGNAL_WINDOW = timedelta(days=120)


def _redis():
    try:
        from src.shared.config.redis_client import get_redis_client

        return get_redis_client()
    except Exception:
        return None


# --- cursor ---------------------------------------------------------------------------------

def new_seed() -> str:
    return secrets.token_hex(6)


def encode_cursor(seed: str, offset: int) -> str:
    return base64.urlsafe_b64encode(f"R|{seed}|{offset}".encode()).decode()


def decode_cursor(cursor: str) -> Optional[tuple[str, int]]:
    """(seed, offset) for a ranked cursor; None for anything else (an older time cursor)."""
    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode()
    except Exception:
        return None
    parts = raw.split("|")
    if len(parts) != 3 or parts[0] != "R":
        return None
    try:
        offset = int(parts[2])
    except ValueError:
        return None
    if offset < 0 or not parts[1].isalnum():
        return None
    return parts[1], offset


# --- sessions and seen --------------------------------------------------------------------------

def _session_key(feed: str, seed: str, viewer_id) -> str:
    return f"feed:session:{feed}:{viewer_id or 'guest'}:{seed}"


def load_session(feed: str, seed: str, viewer_id) -> Optional[dict]:
    client = _redis()
    if client is None:
        return None
    try:
        raw = client.get(_session_key(feed, seed, viewer_id))
        return json.loads(raw) if raw else None
    except Exception:
        log.warning("feed session read failed", exc_info=True)
        return None


def save_session(feed: str, seed: str, viewer_id, session: dict) -> None:
    client = _redis()
    if client is None:
        return
    try:
        client.set(_session_key(feed, seed, viewer_id), json.dumps(session), ex=SESSION_TTL)
    except Exception:
        log.warning("feed session write failed", exc_info=True)


def _seen_key(viewer_id) -> str:
    return f"feed:seen:{viewer_id}"


def seen(viewer_id) -> set:
    if viewer_id is None:
        return set()
    client = _redis()
    if client is None:
        return set()
    try:
        return set(client.smembers(_seen_key(viewer_id)) or ())
    except Exception:
        log.warning("feed seen read failed", exc_info=True)
        return set()


def mark_seen(viewer_id, keys: list[str]) -> None:
    if viewer_id is None or not keys:
        return
    client = _redis()
    if client is None:
        return
    try:
        key = _seen_key(viewer_id)
        pipe = client.pipeline()
        pipe.sadd(key, *keys)
        pipe.expire(key, SEEN_TTL)
        pipe.scard(key)
        size = pipe.execute()[-1]
        # Kept small: a very long history only needs its recent part.
        if size and size > SEEN_MAX:
            client.spop(key, size - SEEN_MAX)
    except Exception:
        log.warning("feed seen write failed", exc_info=True)


# --- the pool -------------------------------------------------------------------------------

def _styles(raw) -> tuple:
    return tuple(s for s in (raw or ()) if isinstance(s, str))


def pool(db: Session, piece_query, post_query, limit: int = POOL):
    """The newest `limit` posts across [piece_query] and [post_query] as ranking candidates,
    and the (created_at, id) the pool stops at when there are older ones (None when the pool
    holds everything)."""
    rows = []
    if piece_query is not None:
        q = piece_query.with_only_columns(
            Piece.id, Piece.user_id, Piece.created_at, Piece.medium, Piece.style_tags
        ).order_by(Piece.created_at.desc(), Piece.id.desc()).limit(limit + 1)
        rows += [("piece", *r) for r in db.execute(q).all()]
    if post_query is not None:
        q = post_query.with_only_columns(Post.id, Post.user_id, Post.created_at).order_by(
            Post.created_at.desc(), Post.id.desc()
        ).limit(limit + 1)
        rows += [("post", r[0], r[1], r[2], None, None) for r in db.execute(q).all()]
    rows.sort(key=lambda r: (r[3], r[1]), reverse=True)
    cutoff = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1]
        cutoff = (last[3], last[1])

    piece_ids = [r[1] for r in rows if r[0] == "piece"]
    post_ids = [r[1] for r in rows if r[0] == "post"]
    counts = {
        "piece": (
            social_dao.batch_like_counts(db, "piece", piece_ids),
            social_dao.batch_comment_counts(db, "piece", piece_ids),
            social_dao.batch_save_counts(db, "piece", piece_ids),
        ),
        "post": (
            social_dao.batch_like_counts(db, "post", post_ids),
            social_dao.batch_comment_counts(db, "post", post_ids),
            social_dao.batch_save_counts(db, "post", post_ids),
        ),
    }
    try:
        from src.modules.catalog import piece_terms
    except Exception:  # pragma: no cover
        piece_terms = None
    candidates = []
    for kind, item_id, author_id, created_at, medium, styles in rows:
        # Old ids ("oil", "expressionist") as the names taste is kept in.
        if piece_terms is not None and kind == "piece":
            medium = piece_terms.display_medium(medium)
            styles = piece_terms.display_styles(_styles(styles))
        likes, comments, saves = counts[kind]
        candidates.append(
            ranking.Candidate(
                kind=kind,
                id=str(item_id),
                author_id=str(author_id),
                created_at=created_at,
                medium=medium,
                styles=_styles(styles),
                likes=likes.get(item_id, 0),
                comments=comments.get(item_id, 0),
                saves=saves.get(item_id, 0),
            )
        )
    return candidates, cutoff


# --- the viewer ---------------------------------------------------------------------------------

def _add(counts: dict, key, amount: float) -> None:
    if key:
        counts[key] = counts.get(key, 0) + amount


def viewer_signals(db: Session, viewer_id: Optional[uuid.UUID], *, with_seen: bool) -> ranking.Viewer:
    """Everything the ranking knows about the viewer, in a fixed number of queries. A guest is
    an empty Viewer (the feed then ranks on freshness and engagement)."""
    if viewer_id is None:
        return ranking.Viewer()
    since = datetime.now(timezone.utc) - SIGNAL_WINDOW
    followed = {
        str(i)
        for i in db.execute(
            select(Follow.following_id).where(
                Follow.follower_id == viewer_id, Follow.status == "accepted"
            )
        ).scalars()
    }

    interactions: dict = {}
    mediums: dict = {}
    styles: dict = {}
    # Each like, save or comment on someone's work brings you closer to them; a save says
    # the most. Liked and saved pieces also say what you like to look at.
    for model, weight in ((Like, 1.0), (Save, 2.0), (Comment, 1.5)):
        piece_rows = db.execute(
            select(Piece.user_id, Piece.medium, Piece.style_tags)
            .join(model, model.target_id == Piece.id)
            .where(model.user_id == viewer_id, model.target_type == "piece", model.created_at >= since)
        ).all()
        for author_id, medium, tags in piece_rows:
            _add(interactions, str(author_id), weight)
            if model is not Comment:
                _add(mediums, (medium or "").strip().lower(), weight)
                for tag in _styles(tags):
                    _add(styles, tag.strip().lower(), weight)
        post_counts = db.execute(
            select(Post.user_id, func.count())
            .join(model, model.target_id == Post.id)
            .where(model.user_id == viewer_id, model.target_type == "post", model.created_at >= since)
            .group_by(Post.user_id)
        ).all()
        for author_id, count in post_counts:
            _add(interactions, str(author_id), weight * count)

    # A conversation counts as a few likes.
    for one, two in db.execute(
        select(Conversation.participant_one_id, Conversation.participant_two_id).where(
            or_(Conversation.participant_one_id == viewer_id, Conversation.participant_two_id == viewer_id)
        )
    ).all():
        other = two if one == viewer_id else one
        _add(interactions, str(other), 3.0)

    viewer = db.get(User, viewer_id)
    for name in (viewer.profile_mediums or []) if viewer is not None else []:
        if isinstance(name, str):
            _add(mediums, name.strip().lower(), 2.0)

    # The display names: old ids ("oil") count as their medium on the list.
    try:
        from src.modules.catalog import piece_terms

        named: dict = {}
        for key, value in mediums.items():
            _add(named, (piece_terms.display_medium(key) or key).lower(), value)
        mediums = named
    except Exception:
        pass

    return ranking.Viewer(
        id=str(viewer_id),
        followed=followed,
        interactions=interactions,
        mediums=mediums,
        styles=styles,
        seen=seen(viewer_id) if with_seen else set(),
    )
