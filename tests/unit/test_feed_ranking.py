"""The ranked home feed and Explore (ranking.py, feed_rank.py; the user's call on 28 Dec 2026):
Instagram-style scoring, a little different each visit, every event after every fifth post
and never first."""
from datetime import datetime, timedelta, timezone

import pytest

from src.modules.feeds import feed_rank, ranking
from src.modules.feeds.ranking import EXPLORE, HOME, Candidate, Viewer

NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)


def _c(i, *, author="a", kind="piece", hours=1, likes=0, comments=0, saves=0, medium=None, styles=()):
    return Candidate(
        kind=kind, id=str(i), author_id=author, created_at=NOW - timedelta(hours=hours),
        medium=medium, styles=tuple(styles), likes=likes, comments=comments, saves=saves,
    )


def _no_jitter(monkeypatch):
    monkeypatch.setattr(ranking, "jitter", lambda seed, key, w: 1.0)


# --- the factors ----------------------------------------------------------------------------

def test_freshness_halves_every_half_life_and_never_hits_zero():
    fresh = ranking.freshness(NOW, NOW, HOME)
    two_days = ranking.freshness(NOW - timedelta(hours=48), NOW, HOME)
    assert fresh == pytest.approx(1.0)
    assert two_days == pytest.approx(HOME.freshness_floor + (1 - HOME.freshness_floor) / 2)
    assert ranking.freshness(NOW - timedelta(days=365), NOW, HOME) >= HOME.freshness_floor
    # Explore cares less about age.
    assert ranking.freshness(NOW - timedelta(days=3), NOW, EXPLORE) > ranking.freshness(
        NOW - timedelta(days=3), NOW, HOME)


def test_a_save_says_more_than_a_like_and_counts_are_log_scaled():
    liked = ranking.engagement(_c(1, likes=4), HOME)
    saved = ranking.engagement(_c(2, saves=4), HOME)
    assert saved > liked > ranking.engagement(_c(3), HOME) == 1
    viral = ranking.engagement(_c(4, likes=10_000), HOME)
    assert viral < 12  # log-scaled: one viral post doesn't bury everything


def test_closeness_follows_and_interactions_on_home_but_pushes_followed_down_on_explore():
    viewer = Viewer(id="me", followed={"f"}, interactions={"liked": 6})
    stranger, followed, liked = _c(1, author="s"), _c(2, author="f"), _c(3, author="liked")
    assert ranking.closeness(followed, viewer, HOME) > ranking.closeness(stranger, viewer, HOME)
    assert ranking.closeness(liked, viewer, HOME) > ranking.closeness(stranger, viewer, HOME)
    assert ranking.closeness(followed, viewer, EXPLORE) < ranking.closeness(stranger, viewer, EXPLORE)


def test_taste_matches_medium_and_styles():
    viewer = Viewer(id="me", mediums={"painting": 4, "drawing": 1}, styles={"abstract": 3})
    assert ranking.taste_match(_c(1, medium="Painting", styles=["Abstract"]), viewer) == 1.0
    assert 0 < ranking.taste_match(_c(2, medium="Drawing"), viewer) < 0.5
    assert ranking.taste_match(_c(3, medium="Video"), viewer) == 0
    assert ranking.taste_match(_c(4, medium="Painting"), Viewer()) == 0


def test_jitter_is_fixed_for_a_seed_and_differs_between_seeds():
    assert ranking.jitter("s1", "piece:1", HOME) == ranking.jitter("s1", "piece:1", HOME)
    values = {round(ranking.jitter(f"s{i}", "piece:1", HOME), 6) for i in range(20)}
    assert len(values) > 15


def test_something_seen_drops(monkeypatch):
    _no_jitter(monkeypatch)
    seen_one = _c(1)
    viewer = Viewer(id="me", seen={seen_one.key})
    assert ranking.score(seen_one, viewer, NOW, "s", HOME) == pytest.approx(
        ranking.score(seen_one, Viewer(id="me"), NOW, "s", HOME) * HOME.seen)


# --- the order --------------------------------------------------------------------------------

def test_the_best_post_leads_and_followed_artists_rise(monkeypatch):
    _no_jitter(monkeypatch)
    viewer = Viewer(id="me", followed={"friend"})
    old_quiet = _c("old", author="x", hours=24 * 10)
    new_loved = _c("loved", author="y", hours=2, likes=30, saves=10)
    friend = _c("friend", author="friend", hours=3, likes=2)
    plain = _c("plain", author="z", hours=3, likes=2)
    order = [c.id for c in ranking.rank([old_quiet, plain, friend, new_loved], viewer,
                                        now=NOW, seed="s", weights=HOME)]
    assert order[0] == "loved"
    assert order.index("friend") < order.index("plain")
    assert order[-1] == "old"


def test_each_visit_opens_differently_but_strong_posts_stay_near_the_top():
    pool = [_c(i, author=f"a{i}", hours=2 + i % 5, likes=5) for i in range(40)]
    star = _c("star", author="star", hours=1, likes=400, saves=150)
    firsts = set()
    for n in range(12):
        order = ranking.rank(pool + [star], Viewer(id="me"), now=NOW, seed=f"seed{n}", weights=HOME)
        firsts.add(order[1].id)
        assert [c.id for c in order].index("star") < 5
    assert len(firsts) > 3


def test_seen_posts_give_way_to_new_ones(monkeypatch):
    _no_jitter(monkeypatch)
    a, b = _c("a", author="x", likes=10), _c("b", author="y", likes=8)
    first = ranking.rank([a, b], Viewer(id="me"), now=NOW, seed="s", weights=HOME)
    again = ranking.rank([a, b], Viewer(id="me", seen={a.key}), now=NOW, seed="s", weights=HOME)
    assert [c.id for c in first] == ["a", "b"]
    assert [c.id for c in again] == ["b", "a"]


def test_one_artist_doesnt_run_and_one_kind_doesnt_run(monkeypatch):
    _no_jitter(monkeypatch)
    prolific = [_c(f"p{i}", author="busy", likes=50 - i) for i in range(4)]
    others = [_c(f"o{i}", author=f"o{i}", likes=5 - i) for i in range(4)]
    order = ranking.rank(prolific + others, Viewer(), now=NOW, seed="s", weights=HOME)
    authors = [c.author_id for c in order]
    # The busy artist repeats within author_gap only once nobody else is left.
    for i, author in enumerate(authors):
        if author == "busy" and "busy" in authors[max(0, i - HOME.author_gap):i]:
            assert set(authors[i:]) == {"busy"}, authors
    assert authors[0] == "busy" and authors[1] != "busy"

    pieces = [_c(f"pc{i}", author=f"x{i}", likes=40 - i) for i in range(6)]
    scenes = [_c(f"sc{i}", author=f"y{i}", kind="post", likes=1) for i in range(3)]
    kinds = [c.kind for c in ranking.rank(pieces + scenes, Viewer(), now=NOW, seed="s", weights=HOME)]
    # While Scenes are left to break it up, no run of pieces is longer than kind_run.
    last_scene = max(i for i, k in enumerate(kinds) if k == "post")
    run = 0
    for kind in kinds[: last_scene + 1]:
        run = run + 1 if kind == "piece" else 0
        assert run <= HOME.kind_run


def test_your_own_post_from_the_last_hour_comes_first(monkeypatch):
    _no_jitter(monkeypatch)
    viewer = Viewer(id="me")
    mine_new = Candidate("post", "mine", "me", NOW - timedelta(minutes=20))
    mine_old = Candidate("piece", "old", "me", NOW - timedelta(hours=3))
    loved = _c("loved", author="y", hours=1, likes=500, saves=100)
    order = [c.id for c in ranking.rank([loved, mine_old, mine_new], viewer, now=NOW, seed="s",
                                        weights=HOME, pin_own=True)]
    assert order[0] == "mine"
    assert order[1] == "loved"
    # Explore doesn't pin.
    order = [c.id for c in ranking.rank([loved, mine_new], viewer, now=NOW, seed="s", weights=EXPLORE)]
    assert order[0] == "loved"


# --- events -----------------------------------------------------------------------------------

def test_events_go_after_every_fifth_post_never_first():
    assert ranking.event_positions(40, 3) == [5, 10, 15]
    assert ranking.event_positions(7, 3) == [5, 7, 7]  # the rest after the last post
    assert ranking.event_positions(1, 2) == [1, 1]
    assert ranking.event_positions(0, 2) == []
    assert ranking.event_positions(20, 0) == []


def test_a_page_places_its_events_after_their_posts():
    keys = [f"piece:{i}" for i in range(1, 8)]
    items = {k: k for k in keys}
    page = ranking.interleave(0, keys, items, [(5, "E1"), (7, "E2"), (7, "E3")])
    assert page == keys[:5] + ["E1"] + keys[5:] + ["E2", "E3"]
    assert page[0] != "E1"

    # The second page counts places from its offset; a post gone since doesn't move the event.
    keys2 = [f"piece:{i}" for i in range(21, 26)]
    items2 = {k: k for k in keys2 if k != "piece:22"}
    page2 = ranking.interleave(20, keys2, items2, [(25, "E5")])
    assert page2 == ["piece:21", "piece:23", "piece:24", "piece:25", "E5"]

    # No post on the page: no event either (an event never opens the feed).
    assert ranking.interleave(0, ["piece:1"], {}, [(1, "E")]) == []


# --- cursor, sessions, seen ------------------------------------------------------------------------

def test_a_ranked_cursor_round_trips_and_an_old_time_cursor_is_not_one():
    cursor = feed_rank.encode_cursor("abc123", 40)
    assert feed_rank.decode_cursor(cursor) == ("abc123", 40)
    import base64

    old = base64.urlsafe_b64encode(b"2026-12-01T00:00:00+00:00|8c5e1f9e-0000-0000-0000-000000000000").decode()
    assert feed_rank.decode_cursor(old) is None
    assert feed_rank.decode_cursor("not base64 !!") is None
    bad = base64.urlsafe_b64encode(b"R|ab;cd|-3").decode()
    assert feed_rank.decode_cursor(bad) is None


class _FakeRedis:
    def __init__(self):
        self.data, self.sets = {}, {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ex=None):
        self.data[key] = value

    def smembers(self, key):
        return set(self.sets.get(key, set()))

    def spop(self, key, count):
        for _ in range(count):
            self.sets[key].pop()

    def pipeline(self):
        redis = self

        class _Pipe:
            def __init__(self):
                self.ops = []

            def sadd(self, key, *members):
                self.ops.append(lambda: redis.sets.setdefault(key, set()).update(members))

            def expire(self, key, ttl):
                self.ops.append(lambda: True)

            def scard(self, key):
                self.ops.append(lambda: len(redis.sets.get(key, set())))

            def execute(self):
                return [op() for op in self.ops]

        return _Pipe()


def test_sessions_and_seen_live_in_redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(feed_rank, "_redis", lambda: fake)
    session = {"items": [["piece", "1"]], "events": ["e"], "cutoff": None}
    feed_rank.save_session("home", "seed", "me", session)
    assert feed_rank.load_session("home", "seed", "me") == session
    # Another viewer can't read it with the same seed.
    assert feed_rank.load_session("home", "seed", "you") is None

    feed_rank.mark_seen("me", ["piece:1", "post:2"])
    assert feed_rank.seen("me") == {"piece:1", "post:2"}
    assert feed_rank.seen(None) == set()
    monkeypatch.setattr(feed_rank, "SEEN_MAX", 3)
    feed_rank.mark_seen("me", ["piece:3", "piece:4", "piece:5"])
    assert len(feed_rank.seen("me")) == 3


def test_redis_down_never_fails_the_feed(monkeypatch):
    class _Down:
        def __getattr__(self, name):
            raise ConnectionError("down")

    monkeypatch.setattr(feed_rank, "_redis", lambda: _Down())
    feed_rank.save_session("home", "seed", "me", {"items": []})
    assert feed_rank.load_session("home", "seed", "me") is None
    feed_rank.mark_seen("me", ["piece:1"])
    assert feed_rank.seen("me") == set()
    monkeypatch.setattr(feed_rank, "_redis", lambda: None)
    assert feed_rank.load_session("home", "seed", "me") is None


# --- a whole page --------------------------------------------------------------------------------

def test_pages_keep_one_order_carry_events_and_never_open_on_an_event(monkeypatch):
    import uuid as _uuid

    from flask import Flask

    from src.modules.feeds import feeds_controller as fc
    from src.shared.models.piece import Piece
    from src.shared.models.post import Post
    from sqlalchemy import select

    ids = [str(_uuid.uuid4()) for _ in range(7)]
    pool = [_c(i, author=f"a{n}", hours=n + 1, likes=10 - n) for n, i in enumerate(ids)]
    fake = _FakeRedis()
    monkeypatch.setattr(feed_rank, "_redis", lambda: fake)
    monkeypatch.setattr(feed_rank, "pool", lambda db, pq, po: (pool, None))
    monkeypatch.setattr(feed_rank, "viewer_signals", lambda db, v, with_seen: Viewer())
    monkeypatch.setattr(fc.block_dao, "blocked_user_ids", lambda db, v: set())
    monkeypatch.setattr(fc, "_ranked_events", lambda db, v, hidden: ["e1", "e2"])
    monkeypatch.setattr(
        fc, "_event_cards_by_id", lambda db, wanted, v: {e: {"id": e} for e in wanted}
    )

    class _Row:
        def __init__(self, i):
            self.id = _uuid.UUID(i)

    class _DB:
        def execute(self, stmt):
            class _R:
                def scalars(self_inner):
                    return [_Row(i) for i in ids]
            return _R()

    def enrich(db, pieces, posts, viewer):
        return [(None, p.id, {"type": "piece", "id": str(p.id)}) for p in pieces]

    monkeypatch.setattr(fc, "_enrich_items", enrich)
    pq = select(Piece)
    app = Flask(__name__)

    def page(cursor=None):
        url = "/?include=events&limit=4" + (f"&cursor={cursor}" if cursor else "")
        with app.test_request_context(url):
            return fc._ranked_response(
                _DB(), "home", pq, None, None, weights=HOME, with_events=True
            )

    first = page()
    kinds = [item["type"] for item in first["items"]]
    assert kinds[0] == "piece"
    assert len([k for k in kinds if k == "piece"]) == 4
    # Nothing after post 5 yet: no event on a 4-post first page.
    assert "event" not in kinds
    second = page(first["nextCursor"])
    shown = [i["id"] for i in first["items"]] + [i["id"] for i in second["items"] if i["type"] == "piece"]
    assert sorted(shown) == sorted(ids)  # every post once, none twice
    events = [i for i in second["items"] if i["type"] == "event"]
    assert [e["event"]["id"] for e in events] == ["e1", "e2"]
    # e1 after the 5th post (the first on this page), e2 after the last.
    assert second["items"][1]["type"] == "event"
    assert second["items"][-1]["type"] == "event"
    assert second["nextCursor"] is None
    # The same first page again, same order (back from a piece), not a new ranking.
    again = page(first["refreshCursor"])
    assert [i["id"] for i in again["items"]] == [i["id"] for i in first["items"]]
    assert again["refreshCursor"] == first["refreshCursor"]


def test_past_the_ranked_pool_older_posts_follow_by_time(monkeypatch):
    import uuid as _uuid
    from datetime import datetime as _dt

    from flask import Flask

    from src.modules.feeds import feeds_controller as fc

    cutoff_id = _uuid.uuid4()
    pool = [_c("p1", author="x")]
    pool[0].id = str(_uuid.uuid4())
    monkeypatch.setattr(feed_rank, "_redis", lambda: None)
    monkeypatch.setattr(feed_rank, "pool", lambda db, pq, po: (pool, (_dt(2026, 1, 1, tzinfo=timezone.utc), cutoff_id)))
    monkeypatch.setattr(feed_rank, "viewer_signals", lambda db, v, with_seen: Viewer())
    monkeypatch.setattr(fc.block_dao, "blocked_user_ids", lambda db, v: set())
    monkeypatch.setattr(fc, "_enrich_items", lambda db, pieces, posts, v: [])
    captured = {}
    monkeypatch.setattr(fc, "_paginated_response", lambda db, pq, po, v: captured.setdefault("chrono", True) and {"items": []})
    app = Flask(__name__)
    with app.test_request_context("/?limit=5"):
        first = fc._ranked_response(None, "home", None, None, None, weights=HOME)
    assert feed_rank.decode_cursor(first["nextCursor"]) is None  # a time cursor
    assert fc._decode_cursor(first["nextCursor"]) == (_dt(2026, 1, 1, tzinfo=timezone.utc), cutoff_id)
    with app.test_request_context(f"/?limit=5&cursor={first['nextCursor']}"):
        fc._ranked_response(None, "home", None, None, None, weights=HOME)
    assert captured == {"chrono": True}
