"""The home feed's photos, series, cursor and Available filter (BACKEND_CHANGES B29), without a
database. (For You's ranking was taken out on 23 Dec 2026: newest first.)

Runs with `pytest tests/unit/test_feed_extras.py --noconftest`; the feeds against Postgres are in
tests/api/test_feed_b29.py.
"""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from src.modules.feeds import feed_extras
from src.shared.models.piece import Piece

NOW = datetime(2026, 11, 7, 12, tzinfo=timezone.utc)


def _sql(expr):
    compiled = expr.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": False})
    return str(compiled), compiled.params


def test_available_is_for_sale_and_live():
    sql, params = _sql(feed_extras.available_only(select(Piece)))

    assert "pieces.is_for_sale IS true" in sql and "pieces.status = %(status_1)s" in sql
    assert params["status_1"] == "live"


@pytest.mark.parametrize("raw, wants", [("1", True), ("true", True), (None, False), ("0", False), ("", False)])
def test_available_is_asked_with_1(raw, wants):
    assert feed_extras.wants_available(raw) is wants


class _Db:
    """Answers the series queries in turn."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.statements = []

    def execute(self, stmt):
        self.statements.append(stmt)
        answer = self.answers.pop(0)
        return SimpleNamespace(all=lambda: answer, scalars=lambda: answer)


def _piece(title, status="live", for_sale=True):
    return SimpleNamespace(
        id=uuid.uuid4(), title=title, media_url=f"https://cdn.test/{title}.jpg", status=status,
        is_for_sale=for_sale, listing_type="fixed",
    )


def test_a_series_lists_its_pieces_in_order_with_state_and_photos():
    series_id = uuid.uuid4()
    one, two, three = _piece("I"), _piece("II", status="sold"), _piece("III")
    db = _Db(
        [(two.id, series_id)],  # the page's piece is in a series
        [SimpleNamespace(id=series_id, name="Paper Planes")],
        [(series_id, one), (series_id, two), (series_id, three)],
        [(one.id, 3), (two.id, 1)],  # photo counts
    )

    result = feed_extras.series_for_pieces(db, [two.id, uuid.uuid4()])

    assert list(result) == [two.id], "a piece in no series has no series"
    series = result[two.id]
    assert series["name"] == "Paper Planes"
    assert series["pieceIds"] == [str(one.id), str(two.id), str(three.id)]
    assert [(p["title"], p["listingState"], p["imageCount"]) for p in series["previewPieces"]] == [
        ("I", "available", 3), ("II", "collected", 1), ("III", "available", 1),
    ]
    members = str(db.statements[2].compile(dialect=postgresql.dialect()))
    assert "pieces.deleted_at IS NULL" in members and "ORDER BY series_pieces.series_id, series_pieces.position" in members


def test_no_series_asks_once():
    db = _Db([])

    assert feed_extras.series_for_pieces(db, [uuid.uuid4()]) == {}
    assert len(db.statements) == 1
    assert feed_extras.series_for_pieces(db, []) == {}


def test_a_series_preview_stops_at_six():
    series_id = uuid.uuid4()
    pieces = [_piece(f"P{i}") for i in range(9)]
    db = _Db(
        [(pieces[0].id, series_id)],
        [SimpleNamespace(id=series_id, name="Long")],
        [(series_id, p) for p in pieces],
        [],
    )

    series = feed_extras.series_for_pieces(db, [pieces[0].id])[pieces[0].id]

    assert len(series["pieceIds"]) == 9
    assert len(series["previewPieces"]) == feed_extras.SERIES_PREVIEW


def test_the_cursor_is_newest_first_and_a_ranked_one_still_goes_on():
    """For You's cursor is the shared newest-first one; one from when it was ranked
    ("r<rank>|<time>|<id>") drops its rank and goes on from the same place."""
    import base64

    from src.modules.feeds import feeds_controller

    item = uuid.uuid4()
    cursor = feeds_controller._encode_cursor(NOW, item)
    assert feeds_controller._decode_cursor(cursor) == (NOW, item)
    ranked = base64.urlsafe_b64encode(f"r2|{NOW.isoformat()}|{item}".encode()).decode()
    assert feeds_controller._decode_cursor(ranked) == (NOW, item)
    assert feeds_controller._decode_cursor("nonsense") is None
