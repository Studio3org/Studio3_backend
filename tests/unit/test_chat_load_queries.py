"""Chats load in a few queries, not a few per chat.

The Messages list asked the database three times per row (~60 round trips for a page of 20),
the unread badge once per open chat, and opening a chat ~11 times in a row, one of them a
commit that made the rest reload what they had already read. These pin the batched versions.

Runs without Postgres (`pytest tests/unit/test_chat_load_queries.py --noconftest`): the badge
query runs on SQLite against the rule it replaced; the Postgres-only ones (`DISTINCT ON`) are
compiled and read.
"""
import random
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from flask import Flask, g
from sqlalchemy import create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from src.modules.chat import chat_controller, chat_dao
from src.shared.models.chat import ChatMessage, Conversation

ME = uuid.uuid4()
THEM = uuid.uuid4()
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _pg(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


# --- the unread badge: one query, same answer -----------------------------------------------

@pytest.fixture
def sqlite_db():
    engine = create_engine("sqlite://")
    Conversation.__table__.create(engine)
    ChatMessage.__table__.create(engine)
    with Session(engine) as db:
        yield db


def _old_count(conversations, last_sender_of, user_id) -> int:
    """The badge as it was counted before: per open chat, skipping muted ones."""
    total = 0
    for c in conversations:
        if user_id not in (c.participant_one_id, c.participant_two_id) or c.status != "open":
            continue
        if chat_dao.is_muted_for(c, user_id):
            continue
        if chat_dao.is_unread_for(c, user_id, last_sender_of.get(c.id)):
            total += 1
    return total


def test_the_badge_counts_what_it_counted_before_in_one_query(sqlite_db):
    rng = random.Random(7)
    people = [ME, THEM] + [uuid.uuid4() for _ in range(14)]
    conversations, last_sender_of, pairs = [], {}, set()
    for n in range(120):
        one, two = rng.sample(people, 2)
        if frozenset((one, two)) in pairs:  # one chat per pair of people
            continue
        pairs.add(frozenset((one, two)))
        last_at = T0 + timedelta(minutes=n)

        def maybe(offset):
            return rng.choice([None, last_at + timedelta(seconds=offset)])

        c = Conversation(
            participant_one_id=one,
            participant_two_id=two,
            status=rng.choice(["open", "open", "open", "pending", "closed"]),
            last_message_at=last_at,
            participant_one_read_at=maybe(rng.choice([-30, 30])),
            participant_two_read_at=maybe(rng.choice([-30, 30])),
            participant_one_muted_at=rng.choice([None, None, T0]),
            participant_two_muted_at=rng.choice([None, None, T0]),
        )
        sqlite_db.add(c)
        sqlite_db.flush()
        for k in range(rng.randint(0, 3)):
            sender = rng.choice([one, two])
            sqlite_db.add(ChatMessage(
                conversation_id=c.id, sender_id=sender, body=f"m{k}",
                created_at=last_at - timedelta(seconds=10 * (3 - k)),
            ))
            last_sender_of[c.id] = sender
        conversations.append(c)
    sqlite_db.commit()

    expected = {user_id: _old_count(conversations, last_sender_of, user_id) for user_id in people}
    queries = []
    real_execute = sqlite_db.execute
    sqlite_db.execute = lambda *a, **k: queries.append(a[0]) or real_execute(*a, **k)
    for user_id in people:
        assert chat_dao.count_unread_inbox(sqlite_db, user_id) == expected[user_id]
    assert len(queries) == len(people)  # one per badge, whatever the number of chats
    assert len(conversations) > 50
    # The data exercises the rule: counted and left-out chats for the same person.
    mine = [c for c in conversations if ME in (c.participant_one_id, c.participant_two_id)]
    assert 0 < _old_count(conversations, last_sender_of, ME) < len(mine)


def test_a_muted_chat_and_one_whose_last_message_is_mine_are_not_counted(sqlite_db):
    def chat(muted=False, last_from=None, read_at=None):
        them = uuid.uuid4()
        last_from = last_from or them
        c = Conversation(
            participant_one_id=ME, participant_two_id=them, status="open",
            last_message_at=T0, participant_one_read_at=read_at,
            participant_one_muted_at=T0 if muted else None,
        )
        sqlite_db.add(c)
        sqlite_db.flush()
        sqlite_db.add(ChatMessage(conversation_id=c.id, sender_id=last_from, body="hi", created_at=T0))
        return c

    chat()                                        # counted
    chat(muted=True)                              # muted
    chat(last_from=ME)                            # my own last word
    chat(read_at=T0 + timedelta(seconds=1))       # read since
    sqlite_db.commit()
    assert chat_dao.count_unread_inbox(sqlite_db, ME) == 1


# --- the Messages list: a few queries per page ----------------------------------------------

def test_last_messages_reads_each_chats_newest_in_one_query():
    executed = []
    db = SimpleNamespace(execute=lambda s: executed.append(s) or SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [])))
    assert chat_dao.last_messages(db, []) == {}
    assert executed == []  # nothing asked for an empty page
    chat_dao.last_messages(db, [uuid.uuid4(), uuid.uuid4()])
    sql = _pg(executed[0])
    assert "DISTINCT ON (chat_messages.conversation_id)" in sql
    assert "ORDER BY chat_messages.conversation_id, chat_messages.created_at DESC, chat_messages.id DESC" in sql


def test_a_video_pieces_picture_is_its_first_photo_read_in_one_query():
    executed = []
    db = SimpleNamespace(execute=lambda s: executed.append(s) or SimpleNamespace(all=lambda: []))
    chat_dao._first_photos(db, [uuid.uuid4()])
    sql = _pg(executed[0])
    assert "DISTINCT ON (piece_media.piece_id)" in sql
    assert "ORDER BY piece_media.piece_id, piece_media.sort_order" in sql


class _Results:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return iter(self._rows)

    def all(self):
        return self._rows


def _piece(media_type="image", for_sale=True):
    return SimpleNamespace(
        id=uuid.uuid4(), user_id=THEM, title="Untitled", media_type=media_type,
        media_url="https://cdn/cover.jpg" if media_type == "image" else "https://cdn/cover.mp4",
        price_cents=12000, is_for_sale=for_sale,
    )


def test_pieces_for_a_page_come_in_three_queries_and_read_like_piece_summary():
    photo, video, gone = _piece(), _piece(media_type="video", for_sale=False), _piece()
    artist = SimpleNamespace(id=THEM, username="amarasart")
    answers = iter([
        _Results([photo, video]),                              # pieces (the deleted one isn't)
        _Results([artist]),                                    # their artists
        _Results([(video.id, "https://cdn/first-photo.jpg")]),  # video covers' first photos
    ])
    calls = []
    db = SimpleNamespace(execute=lambda s: calls.append(s) or next(answers))
    chats = [SimpleNamespace(id=uuid.uuid4(), piece_id=p.id) for p in (photo, video, gone)]
    chats.append(SimpleNamespace(id=uuid.uuid4(), piece_id=None))

    out = chat_dao.piece_summaries(db, chats)

    assert len(calls) == 3
    assert out[chats[0].id] == {
        "id": str(photo.id), "title": "Untitled", "imageUrl": "https://cdn/cover.jpg",
        "priceCents": 12000, "artistUsername": "amarasart",
    }
    assert out[chats[1].id]["imageUrl"] == "https://cdn/first-photo.jpg"
    assert out[chats[1].id]["priceCents"] is None
    assert chats[2].id not in out and chats[3].id not in out


def test_no_piece_queries_for_a_page_without_pieces():
    db = SimpleNamespace(execute=lambda s: pytest.fail("asked the database"))
    assert chat_dao.piece_summaries(db, [SimpleNamespace(id=uuid.uuid4(), piece_id=None)]) == {}


def test_a_page_of_chats_asks_each_batch_once_and_builds_the_same_rows(monkeypatch):
    chats = [
        SimpleNamespace(
            id=uuid.uuid4(), participant_one_id=ME, participant_two_id=uuid.uuid4(),
            status="open", last_message_at=T0 + timedelta(minutes=n),
            participant_one_read_at=None, participant_two_read_at=None,
            participant_one_muted_at=None, participant_two_muted_at=None, piece_id=None,
        )
        for n in range(20)
    ]
    people = {c.participant_two_id: SimpleNamespace(
        id=c.participant_two_id, username=f"u{n}", name=f"U {n}", image=None)
        for n, c in enumerate(chats)}
    last = {c.id: SimpleNamespace(sender_id=c.participant_two_id, body=f"hello {n}",
                                  image_url=None, video_url=None)
            for n, c in enumerate(chats[:15])}
    calls = {"users": 0, "last": 0, "pieces": 0}

    def count(name, value):
        def fn(*_a):
            calls[name] += 1
            return value
        return fn

    monkeypatch.setattr(chat_dao, "users_by_ids", count("users", people))
    monkeypatch.setattr(chat_dao, "last_messages", count("last", last))
    monkeypatch.setattr(chat_dao, "piece_summaries", count("pieces", {}))
    monkeypatch.setattr(chat_dao, "list_messages", lambda *_a, **_k: pytest.fail("per-row query"))

    items = chat_controller._inbox_items(object(), chats, ME)

    assert calls == {"users": 1, "last": 1, "pieces": 1}
    for chat, item in zip(chats, items):
        message = last.get(chat.id)
        expected = chat_dao.conversation_to_inbox_dict(
            chat, ME, people[chat.participant_two_id], chat_dao.message_preview(message),
            last_sender_id=message.sender_id if message else None, piece=None,
        )
        # Accepted chats also say who is active (18 Dec 2026); nobody is connected here.
        if chat.status == "open":
            expected["otherParty"].update(online=False, lastActiveAt=None)
        assert item == expected
    assert items[0]["unread"] is True and items[19]["preview"] is None


# --- opening a chat -------------------------------------------------------------------------

def test_the_other_persons_numbers_come_in_one_query():
    executed = []
    db = SimpleNamespace(execute=lambda s: executed.append(s) or SimpleNamespace(one=lambda: (4, 9, 1)))
    assert chat_controller._other_party_stats(db, ME, THEM) == (4, 9, True)
    assert len(executed) == 1
    sql = _pg(executed[0])
    assert "count(follows.id)" in sql and "count(pieces.id)" in sql and "EXISTS" in sql
    assert "follows.status = " in sql and "pieces.deleted_at IS NULL" in sql and "pieces.status != " in sql


def test_opening_a_chat_reads_everything_before_marking_it_read(monkeypatch):
    conversation = SimpleNamespace(
        id=uuid.uuid4(), participant_one_id=ME, participant_two_id=THEM, status="open",
        participant_one_read_at=None, participant_two_read_at=T0,
        participant_one_muted_at=None, participant_two_muted_at=None, piece_id=None,
    )
    them = SimpleNamespace(id=THEM, username="amarasart", name="Amara", image=None)
    me = SimpleNamespace(id=ME, username="me", name="Me", image=None)
    messages = [
        SimpleNamespace(id=uuid.uuid4(), sender_id=s, body="hi", image_url=None, video_url=None,
                        thumbnail_url=None, created_at=T0 - timedelta(minutes=i))
        for i, s in enumerate([THEM, ME, THEM])
    ]
    order = []

    def step(name, value=None):
        def fn(*_a, **_k):
            order.append(name)
            return value
        return fn

    monkeypatch.setattr(chat_controller, "SessionLocal", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(chat_dao, "get_conversation", step("conversation", conversation))
    monkeypatch.setattr(chat_dao, "list_messages", step("messages", messages))
    monkeypatch.setattr(chat_dao, "users_by_ids", step("people", {THEM: them, ME: me}))
    monkeypatch.setattr(chat_controller, "_other_party_stats", step("stats", (4, 9, True)))
    monkeypatch.setattr(chat_dao, "piece_summary", step("piece"))
    monkeypatch.setattr(chat_dao, "mark_read", step("mark_read", T0))
    monkeypatch.setattr(chat_controller, "_broadcast_conversation_read", step("broadcast"))

    with Flask(__name__).test_request_context():
        g.user = {"id": str(ME)}
        body, status = chat_controller.get_thread(str(conversation.id))

    assert status == 200
    assert order == ["conversation", "messages", "people", "stats", "piece", "mark_read", "broadcast"]
    assert body["otherParty"] == {
        "id": str(THEM), "username": "amarasart", "name": "Amara", "profilePhotoUrl": None,
        "followersCount": 4, "piecesCount": 9, "isFollowing": True, "canMessage": True,
        "online": False, "lastActiveAt": None,  # who is active (18 Dec 2026); nobody connected
    }
    assert [m["sender"]["username"] for m in body["messages"]["items"]] == ["amarasart", "me", "amarasart"]
    assert body["otherPartyReadAt"] == T0.isoformat()
    assert body["muted"] is False
