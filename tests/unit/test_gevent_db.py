"""The psycopg2 wait callback that lets a query yield to other requests under gevent."""
import psycopg2
import pytest
from gevent import monkey
from psycopg2 import extensions

from src.shared.config import gevent_db


class _Conn:
    def __init__(self, states):
        self.states = list(states)

    def poll(self):
        return self.states.pop(0)

    def fileno(self):
        return 7


def test_waits_on_the_socket_until_postgres_answers(monkeypatch):
    waits = []
    monkeypatch.setattr("gevent.socket.wait_read", lambda fd, timeout=None: waits.append(("r", fd)))
    monkeypatch.setattr("gevent.socket.wait_write", lambda fd, timeout=None: waits.append(("w", fd)))
    conn = _Conn([extensions.POLL_WRITE, extensions.POLL_READ, extensions.POLL_READ, extensions.POLL_OK])

    gevent_db.gevent_wait_callback(conn)

    assert waits == [("w", 7), ("r", 7), ("r", 7)]
    assert conn.states == []


def test_an_unknown_poll_state_is_an_error():
    with pytest.raises(psycopg2.OperationalError):
        gevent_db.gevent_wait_callback(_Conn([99]))


def test_left_alone_when_gevent_has_not_patched_sockets(monkeypatch):
    monkeypatch.setattr(monkey, "is_module_patched", lambda name: False)
    assert gevent_db.make_psycopg2_cooperative() is False
    assert extensions.get_wait_callback() is None


def test_installed_in_a_gevent_process(monkeypatch):
    monkeypatch.setattr(monkey, "is_module_patched", lambda name: name == "socket")
    try:
        assert gevent_db.make_psycopg2_cooperative() is True
        assert extensions.get_wait_callback() is gevent_db.gevent_wait_callback
    finally:
        extensions.set_wait_callback(None)
