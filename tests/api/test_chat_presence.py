"""'Active now' / 'Active 5m ago' in chat (18 Dec 2026).

Status goes only to people with an accepted chat (never strangers or pending requests), each
device counts on its own (closing one phone doesn't mark someone offline), a connection that
stops pinging lapses, and the chat and inbox payloads say who is active.
"""
import time

import pytest

from src.modules.chat import chat_dao, presence
from src.shared.realtime.socketio_instance import socketio
from src.shared.utils.jwt_utils import sign_access_token
from tests.factories import make_user


@pytest.fixture
def app(migrated_database):
    """Its own app, so the shared Socket.IO server is bound to it whatever ran before (a test
    that builds another app re-binds it). The test client can't run on the Redis message
    queue the app fans out with, so Socket.IO's in-process manager stands in."""
    from socketio.manager import Manager

    from src.app import create_app

    flask_app = create_app({"TESTING": True, "WTF_CSRF_ENABLED": False})
    manager = Manager()
    manager.set_server(socketio.server)
    socketio.server.manager = manager
    return flask_app


@pytest.fixture
def client(app):
    return app.test_client()


def _socket(app, user):
    token = sign_access_token({"sub": str(user.id), "sessionId": "s"})
    client = socketio.test_client(app, query_string=f"token={token}")
    assert client.is_connected()
    return client


def _presence_events(client):
    return [e["args"][0] for e in client.get_received() if e["name"] == "presence:update"]


@pytest.fixture
def people(db):
    me, friend, stranger = make_user(db), make_user(db), make_user(db)
    chat = chat_dao.create_conversation(db, me.id, friend.id, status="open")
    db.commit()
    return me, friend, stranger, chat


def test_coming_online_is_told_to_chat_partners_only(app, people):
    me, friend, stranger, _ = people
    friend_socket, stranger_socket = _socket(app, friend), _socket(app, stranger)
    friend_socket.get_received()
    stranger_socket.get_received()

    mine = _socket(app, me)

    assert [(e["userId"], e["online"]) for e in _presence_events(friend_socket)] == [(str(me.id), True)]
    assert _presence_events(stranger_socket) == []
    for c in (mine, friend_socket, stranger_socket):
        c.disconnect()


def test_a_pending_request_does_not_share_status(app, db):
    me, them = make_user(db), make_user(db)
    chat_dao.create_conversation(db, me.id, them.id, status="pending")
    db.commit()
    their_socket = _socket(app, them)
    their_socket.get_received()

    mine = _socket(app, me)

    assert _presence_events(their_socket) == []
    mine.disconnect()
    their_socket.disconnect()


def test_going_offline_carries_when_they_were_last_active(app, people):
    me, friend, _, _ = people
    friend_socket = _socket(app, friend)
    mine = _socket(app, me)
    friend_socket.get_received()

    mine.disconnect()

    events = _presence_events(friend_socket)
    assert [(e["userId"], e["online"]) for e in events] == [(str(me.id), False)]
    assert events[0]["lastActiveAt"]
    friend_socket.disconnect()


def test_closing_one_phone_keeps_them_online_on_the_other(app, people):
    me, friend, _, _ = people
    friend_socket = _socket(app, friend)
    phone, tablet = _socket(app, me), _socket(app, me)
    friend_socket.get_received()

    phone.disconnect()

    assert _presence_events(friend_socket) == []
    assert presence.is_online(me.id)
    tablet.disconnect()
    assert not presence.is_online(me.id)
    friend_socket.disconnect()


def test_a_connection_that_stops_pinging_lapses(monkeypatch, people):
    me = people[0]
    presence.touch(me.id, "sid-1")
    assert presence.is_online(me.id)

    later = time.time() + presence.CONNECTION_GRACE_SECONDS + 1
    monkeypatch.setattr(presence.time, "time", lambda: later)
    assert not presence.is_online(me.id)
    assert presence.status([me.id])[str(me.id)]["lastActiveAt"]


def test_a_ping_keeps_the_connection_counted(app, monkeypatch, people):
    me = people[0]
    mine = _socket(app, me)
    start = time.time()
    monkeypatch.setattr(presence.time, "time", lambda: start + 60)
    mine.emit("presence:ping")
    monkeypatch.setattr(presence.time, "time", lambda: start + 100)
    assert presence.is_online(me.id), "pinged at 60s: counted until 135s"
    mine.disconnect()


def test_the_chat_and_inbox_say_who_is_active(app, client, auth_headers, people):
    me, friend, _, chat = people
    friend_socket = _socket(app, friend)

    thread = client.get(f"/api/conversations/{chat.id}", headers=auth_headers(me)).get_json()["data"]
    assert thread["otherParty"]["online"] is True
    assert thread["otherParty"]["lastActiveAt"]

    inbox = client.get("/api/conversations", headers=auth_headers(me)).get_json()["data"]["items"]
    assert inbox[0]["otherParty"]["online"] is True

    friend_socket.disconnect()
    thread = client.get(f"/api/conversations/{chat.id}", headers=auth_headers(me)).get_json()["data"]
    assert thread["otherParty"]["online"] is False
    assert thread["otherParty"]["lastActiveAt"]


def test_a_pending_chat_payload_hides_status(app, client, auth_headers, db):
    me, them = make_user(db), make_user(db)
    chat = chat_dao.create_conversation(db, them.id, me.id, status="pending")
    db.commit()
    their_socket = _socket(app, them)

    thread = client.get(f"/api/conversations/{chat.id}", headers=auth_headers(me)).get_json()["data"]
    assert thread["otherParty"]["online"] is False
    assert thread["otherParty"]["lastActiveAt"] is None
    their_socket.disconnect()
