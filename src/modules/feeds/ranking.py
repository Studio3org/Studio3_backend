"""Ranked home feed and Explore, the way Instagram describes its own (Adam Mosseri's posts on
ranking): gather candidates, predict how much the viewer will care about each one, order by
that, then mix the order so it doesn't read as one long run of the same artist or format.

Pure functions only: the database work is in feed_rank.py. Every score is a product of plain
factors so each one can be read and tuned on its own:

    score = freshness x engagement x closeness x taste x seen x jitter

- freshness: newer is better, halving every `half_life` hours, never below a floor so a much
  loved older post can still surface.
- engagement: likes, comments and saves (a save says the most), log-scaled so one viral post
  doesn't bury the rest.
- closeness (home): you follow the artist, you like, save or comment on their work, you have
  a conversation with them. On Explore the opposite: people you already follow are pushed
  down, because Explore is for finding new artists.
- taste: the piece's medium and styles match what the viewer likes and saves (and the
  mediums on their profile).
- seen: something already shown in the last few days drops, so each visit opens on new work.
- jitter: a seeded random factor, so posts with similar scores trade places on every load
  while the best ones stay near the top. The seed rides in the cursor, so one scroll through
  the feed keeps one order.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

# Your own post from the last hour sits first in your home feed, so you see it went up.
OWN_PIN = timedelta(hours=1)
# An event after every this many posts in the home feed, never first.
EVENT_EVERY = 5


@dataclass(frozen=True)
class Weights:
    half_life_hours: float
    freshness_floor: float
    engagement: float
    save_weight: float
    comment_weight: float
    followed: float
    interaction: float
    taste: float
    seen: float
    jitter: float
    # The same artist again only after this many other posts (when there is a choice).
    author_gap: int
    # At most this many of one kind (piece / Scene) in a row (when there is a choice).
    kind_run: int


HOME = Weights(
    half_life_hours=48, freshness_floor=0.06, engagement=1.0, save_weight=4, comment_weight=2,
    followed=0.8, interaction=0.25, taste=0.6, seen=0.35, jitter=0.3, author_gap=2, kind_run=3,
)
# Explore: discovery. Freshness matters less, saves and taste more, and artists the viewer
# already follows are pushed down (they're on Home).
EXPLORE = Weights(
    half_life_hours=24 * 7, freshness_floor=0.1, engagement=1.0, save_weight=5, comment_weight=2,
    followed=-0.65, interaction=0.0, taste=1.2, seen=0.35, jitter=0.4, author_gap=3, kind_run=4,
)


@dataclass
class Candidate:
    kind: str  # "piece" | "post"
    id: str
    author_id: str
    created_at: datetime
    medium: Optional[str] = None
    styles: tuple = ()
    likes: int = 0
    comments: int = 0
    saves: int = 0

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.id}"


@dataclass
class Viewer:
    id: Optional[str] = None
    followed: set = field(default_factory=set)
    # author id -> how many times the viewer liked, saved or commented on their work lately
    # (a conversation counts as a few).
    interactions: dict = field(default_factory=dict)
    # lower-case medium / style -> weight, from the viewer's likes, saves and profile.
    mediums: dict = field(default_factory=dict)
    styles: dict = field(default_factory=dict)
    # Candidate keys shown to the viewer in the last few days.
    seen: set = field(default_factory=set)


def _utc(t: datetime) -> datetime:
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def freshness(created_at: datetime, now: datetime, w: Weights) -> float:
    hours = max(0.0, (_utc(now) - _utc(created_at)).total_seconds() / 3600)
    return w.freshness_floor + (1 - w.freshness_floor) * 0.5 ** (hours / w.half_life_hours)


def engagement(c: Candidate, w: Weights) -> float:
    weighted = c.likes + w.comment_weight * c.comments + w.save_weight * c.saves
    return 1 + w.engagement * math.log1p(max(0, weighted))


def closeness(c: Candidate, viewer: Viewer, w: Weights) -> float:
    value = 1.0
    if c.author_id in viewer.followed:
        value += w.followed
    count = viewer.interactions.get(c.author_id, 0)
    if count and w.interaction:
        value += min(1.5, w.interaction * math.log1p(count) * 2)
    return max(0.15, value)


def taste_match(c: Candidate, viewer: Viewer) -> float:
    """0 to 1: how well the piece's medium and styles fit what the viewer likes."""
    if not (viewer.mediums or viewer.styles):
        return 0.0
    total = 0.0
    if c.medium:
        top = max(viewer.mediums.values(), default=0) or 1
        total += 0.5 * viewer.mediums.get(c.medium.lower(), 0) / top
    if c.styles:
        top = max(viewer.styles.values(), default=0) or 1
        best = max((viewer.styles.get(s.lower(), 0) for s in c.styles), default=0)
        total += 0.5 * best / top
    return min(1.0, total)


def jitter(seed: str, key: str, w: Weights) -> float:
    """The same for one seed and post, so a cursor's next page keeps the order. Capped at two
    spreads either way, so luck reorders close posts but can't bury a clearly loved one."""
    rng = random.Random(f"{seed}:{key}")
    return math.exp(max(-2.0, min(2.0, rng.gauss(0, 1))) * w.jitter)


def score(c: Candidate, viewer: Viewer, now: datetime, seed: str, w: Weights) -> float:
    value = (
        freshness(c.created_at, now, w)
        * engagement(c, w)
        * closeness(c, viewer, w)
        * (1 + w.taste * taste_match(c, viewer))
        * jitter(seed, c.key, w)
    )
    if c.key in viewer.seen:
        value *= w.seen
    return value


def mix(ranked: list[Candidate], w: Weights, lookahead: int = 30) -> list[Candidate]:
    """The ranked list, reordered just enough that one artist isn't shown twice within
    `author_gap` posts and one kind doesn't run longer than `kind_run`: at each place, the
    best of the next `lookahead` that fits both; else the best that keeps the artist apart;
    else simply the best."""
    rest = list(ranked)
    out: list[Candidate] = []
    while rest:
        recent_authors = {c.author_id for c in out[-w.author_gap:]} if w.author_gap else set()
        run = out[-w.kind_run:] if w.kind_run else []
        run_kind = run[0].kind if len(run) == w.kind_run and len({c.kind for c in run}) == 1 else None
        window = rest[:lookahead]
        pick = next(
            (i for i, c in enumerate(window) if c.author_id not in recent_authors and c.kind != run_kind),
            None,
        )
        if pick is None:
            pick = next((i for i, c in enumerate(window) if c.author_id not in recent_authors), 0)
        out.append(rest.pop(pick))
    return out


def rank(
    candidates: Iterable[Candidate],
    viewer: Viewer,
    *,
    now: datetime,
    seed: str,
    weights: Weights,
    pin_own: bool = False,
) -> list[Candidate]:
    """The feed order. With `pin_own`, the viewer's own posts from the last hour come first,
    newest first."""
    pool = list(candidates)
    pinned: list[Candidate] = []
    if pin_own and viewer.id is not None:
        cutoff = _utc(now) - OWN_PIN
        pinned = sorted(
            (c for c in pool if c.author_id == viewer.id and _utc(c.created_at) >= cutoff),
            key=lambda c: _utc(c.created_at),
            reverse=True,
        )
        keys = {c.key for c in pinned}
        pool = [c for c in pool if c.key not in keys]
    ranked = sorted(
        pool, key=lambda c: (score(c, viewer, now, seed, weights), c.key), reverse=True
    )
    return pinned + mix(ranked, weights)


def event_positions(item_count: int, event_count: int, *, every: int = EVENT_EVERY) -> list[int]:
    """Where each event goes, as the number of posts above it: after every `every` posts, the
    ones left over after the last post. Never first, and none in a feed with no posts."""
    if item_count <= 0 or event_count <= 0:
        return []
    spots = [every * (i + 1) for i in range(event_count)]
    return [min(spot, item_count) for spot in spots]


def interleave(offset: int, keys: list[str], items: dict, events: list[tuple[int, object]]) -> list:
    """One page of the feed: the posts at feed places offset+1.. (by [keys], skipping any no
    longer in [items]), with each event placed after the post at its spot (from
    `event_positions`). An event never opens the feed, and a page with no posts carries none."""
    page = []
    by_spot: dict = {}
    for spot, event in events:
        by_spot.setdefault(spot, []).append(event)
    for place, key in enumerate(keys, start=offset + 1):
        if key in items:
            page.append(items[key])
        if page:
            page.extend(by_spot.pop(place, []))
    return page
