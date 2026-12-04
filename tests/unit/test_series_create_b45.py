"""New series with its pieces (BACKEND_CHANGES B45, testing fix #19).

Runs without a database: `pytest tests/unit/test_series_create_b45.py --noconftest`.
"""
import uuid
from types import SimpleNamespace

import pytest
from flask import Flask, g

from src.modules.series import series_controller, series_dao
from src.shared.utils.app_error import AppError

OWNER = uuid.uuid4()
OTHER = uuid.uuid4()


class _Db:
    def __init__(self):
        self.commits = 0
        self.closed = False

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


@pytest.fixture
def world(monkeypatch):
    pieces = {}
    in_series = {}
    calls = []
    db = _Db()
    old = SimpleNamespace(id=uuid.uuid4(), user_id=OWNER, name="Strolls")

    def piece(owner=OWNER, series=None):
        p = SimpleNamespace(id=uuid.uuid4(), user_id=owner)
        pieces[p.id] = p
        if series is not None:
            in_series[p.id] = series
        return p

    def create_series(_db, user_id, name):
        s = SimpleNamespace(id=uuid.uuid4(), user_id=user_id, name=name, description=None)
        calls.append(("create", name))
        return s

    monkeypatch.setattr(series_controller, "SessionLocal", lambda: db)
    monkeypatch.setattr(series_controller, "get_user_by_id", lambda _db, uid: SimpleNamespace(id=uid))
    monkeypatch.setattr(series_controller, "get_piece", lambda _db, pid: pieces.get(pid))
    monkeypatch.setattr(series_dao, "create_series", create_series)
    monkeypatch.setattr(series_dao, "get_series_for_piece", lambda _db, pid: in_series.get(pid))
    monkeypatch.setattr(
        series_dao,
        "remove_piece_from_series",
        lambda _db, sid, pid: calls.append(("remove", sid, pid)),
    )
    monkeypatch.setattr(
        series_dao,
        "add_piece_to_series",
        lambda _db, s, p, position=None: calls.append(("add", s.name, p.id)),
    )
    monkeypatch.setattr(series_dao, "series_detail_dict", lambda _db, s: {"id": str(s.id), "name": s.name})

    app = Flask(__name__)

    def post(body, user=OWNER):
        with app.test_request_context(json=body):
            g.user = {"id": str(user)}
            return series_controller.create()

    return SimpleNamespace(piece=piece, post=post, calls=calls, old=old, db=db)


def test_creates_with_the_pieces_in_the_order_given(world):
    a, b = world.piece(), world.piece()
    data, status = world.post({"name": "Bodies in Color", "pieceIds": [str(b.id), str(a.id), str(b.id)]})
    assert status == 201
    assert data["name"] == "Bodies in Color"
    assert world.calls == [
        ("create", "Bodies in Color"),
        ("add", "Bodies in Color", b.id),
        ("add", "Bodies in Color", a.id),
    ]


def test_a_piece_in_another_series_moves_into_the_new_one(world):
    moved = world.piece(series=world.old)
    world.post({"name": "Night Studies", "pieceIds": [str(moved.id)]})
    assert ("remove", world.old.id, moved.id) in world.calls
    assert world.calls[-1] == ("add", "Night Studies", moved.id)


@pytest.mark.parametrize("bad", ["not-a-uuid", "theirs", "missing"])
def test_a_piece_that_is_not_yours_makes_nothing(world, bad):
    mine = world.piece()
    other = {
        "not-a-uuid": "not-a-uuid",
        "theirs": str(world.piece(owner=OTHER).id),
        "missing": str(uuid.uuid4()),
    }[bad]
    with pytest.raises(AppError) as e:
        world.post({"name": "X", "pieceIds": [str(mine.id), other]})
    assert e.value.status_code == 404
    assert world.calls == []


def test_piece_ids_must_be_a_list(world):
    with pytest.raises(AppError) as e:
        world.post({"name": "X", "pieceIds": "abc"})
    assert e.value.status_code == 400


def test_no_pieces_still_makes_the_series(world):
    data, status = world.post({"name": "Empty"})
    assert status == 201
    assert world.calls == [("create", "Empty")]


def test_a_profile_pieces_list_says_which_series_each_piece_is_in(monkeypatch):
    from src.modules.bids import auction_list_fields
    from src.modules.feeds import feed_extras
    from src.modules.pieces import pieces_controller

    a, b = SimpleNamespace(id=uuid.uuid4()), SimpleNamespace(id=uuid.uuid4())
    owner = SimpleNamespace(id=OWNER)
    monkeypatch.setattr(pieces_controller, "SessionLocal", _Db)
    monkeypatch.setattr(pieces_controller, "find_user_by_username", lambda _db, _name: owner)
    monkeypatch.setattr(pieces_controller.social_dao, "can_view_content", lambda *_a: True)
    monkeypatch.setattr(pieces_controller, "list_user_pieces", lambda *_a, **_k: [a, b])
    monkeypatch.setattr(pieces_controller, "batch_list_piece_media", lambda *_a: {})
    monkeypatch.setattr(pieces_controller, "piece_to_dict", lambda p, media=None: {"id": str(p.id)})
    monkeypatch.setattr(auction_list_fields, "add_to", lambda *_a: None)
    monkeypatch.setattr(feed_extras, "series_for_pieces", lambda _db, ids: {a.id: {"id": "s1", "name": "Strolls"}})

    with Flask(__name__).test_request_context():
        g.user = {"id": str(OWNER)}
        data, status = pieces_controller.list_for_user("sarah")
    assert status == 200
    assert data == [
        {"id": str(a.id), "series": {"id": "s1", "name": "Strolls"}},
        {"id": str(b.id), "series": None},
    ]
