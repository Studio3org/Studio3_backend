"""Ending soon and the outbid payload (BACKEND_CHANGES B61).

Runs without a database: `pytest tests/unit/test_ending_soon_b61.py --noconftest`.
"""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from src.modules.bids import bid_controller, bid_dao, ending_soon
from src.shared.config.auction_config import bid_increment_cents

NOW = datetime(2026, 12, 31, 18, 0, tzinfo=timezone.utc)
BIDDER = uuid.uuid4()


@pytest.fixture
def sent(monkeypatch):
    calls = []

    from src.modules.notifications import notifications_dao

    monkeypatch.setattr(notifications_dao, "create_and_push", lambda _db, **kw: calls.append(kw))
    return calls


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar(self):
        return self.value


class _Db:
    def __init__(self, rows, told=False):
        self.rows = rows
        self.told = told
        self.rollbacks = 0

    def get(self, _model, key):
        return self.rows.get(key)

    def execute(self, _query):
        return _Result(self.told)

    def rollback(self):
        self.rollbacks += 1


def _auction(minutes=58):
    return SimpleNamespace(
        id=uuid.uuid4(), piece_id=uuid.uuid4(), closes_at=NOW + timedelta(minutes=minutes),
        opens_at=NOW - timedelta(days=7), created_at=NOW - timedelta(days=8),
    )


def _setup(monkeypatch, auction, amount=120000, deleted=False, told=False, highest=True):
    bid = SimpleNamespace(bidder_id=BIDDER, amount_cents=amount)
    monkeypatch.setattr(bid_dao, "get_highest_bid", lambda _db, _id: bid if highest else None)
    return _Db({
        BIDDER: SimpleNamespace(deleted_at=NOW if deleted else None),
        auction.piece_id: SimpleNamespace(title="Tide"),
    }, told=told)


def test_the_message_says_how_long_and_the_lead():
    assert ending_soon.ending_soon_message("Tide", 120000, NOW + timedelta(minutes=58), NOW) == (
        "Tide closes in 1 hour. You're the top bidder at $1,200."
    )
    assert ending_soon.ending_soon_message("Tide", 120050, NOW + timedelta(minutes=12), NOW) == (
        "Tide closes in 12 minutes. You're the top bidder at $1,200.50."
    )
    assert ending_soon.when_phrase(NOW + timedelta(seconds=40), NOW) == "in 1 minute"


def test_the_leader_hears_once_with_title_amount_and_close(monkeypatch, sent):
    auction = _auction()
    db = _setup(monkeypatch, auction)

    assert ending_soon.notify(db, auction, NOW) is True

    (notice,) = sent
    assert notice["user_id"] == BIDDER
    assert notice["type"] == "auction_ending_soon"
    assert (notice["target_type"], notice["target_id"]) == ("piece", auction.piece_id)
    assert notice["payload"] == {
        "pieceTitle": "Tide", "amountCents": 120000, "closesAt": auction.closes_at.isoformat(),
    }
    assert notice["title"] == "Ending soon"
    assert notice["body"] == "Tide closes in 1 hour. You're the top bidder at $1,200."


def test_already_told_no_bids_or_a_deleted_leader_send_nothing(monkeypatch, sent):
    auction = _auction()
    assert ending_soon.notify(_setup(monkeypatch, auction, told=True), auction, NOW) is False
    assert ending_soon.notify(_setup(monkeypatch, auction, highest=False), auction, NOW) is False
    assert ending_soon.notify(_setup(monkeypatch, auction, deleted=True), auction, NOW) is False
    assert sent == []


def test_a_failed_send_rolls_back_and_does_not_raise(monkeypatch):
    from src.modules.notifications import notifications_dao

    def boom(_db, **_kw):
        raise RuntimeError("push down")

    monkeypatch.setattr(notifications_dao, "create_and_push", boom)
    auction = _auction()
    db = _setup(monkeypatch, auction)
    assert ending_soon.notify(db, auction, NOW) is False
    assert db.rollbacks == 1


def _sql(query) -> str:
    return str(query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_due_auctions_are_live_and_close_between_five_minutes_and_an_hour():
    sql = _sql(ending_soon.due_auctions_query(NOW))
    assert "auctions.status = 'live'" in sql
    assert "auctions.closes_at > '2026-12-31 18:05:00+00:00'" in sql
    assert "auctions.closes_at <= '2026-12-31 19:00:00+00:00'" in sql


def test_already_told_only_counts_this_auction():
    auction = _auction()
    sql = _sql(ending_soon.already_told_query(BIDDER, auction))
    assert "notifications.type = 'auction_ending_soon'" in sql
    assert str(auction.piece_id).replace("-", "") in sql.replace("-", "")
    assert "notifications.created_at >= '2026-12-24 18:00:00+00:00'" in sql


def test_the_job_is_scheduled():
    from src.jobs.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["auction-ending-soon"]
    assert entry["task"] == "auctions.ending_soon"
    assert entry["schedule"] == 300.0


def test_outbid_carries_the_title_and_the_bid_that_would_lead(monkeypatch, sent):
    previous = SimpleNamespace(bidder_id=uuid.uuid4())
    piece = SimpleNamespace(id=uuid.uuid4(), title="Tide")
    bid = SimpleNamespace(id=uuid.uuid4(), amount_cents=120000)

    bid_controller._notify(None, None, piece, SimpleNamespace(id=BIDDER), bid, previous)

    placed, outbid = sent
    assert outbid["type"] == "outbid"
    assert outbid["payload"] == {
        "amountCents": 120000,
        "pieceTitle": "Tide",
        "minNextBidCents": 120000 + bid_increment_cents(120000),
    }
    assert placed["payload"] == {"amountCents": 120000}
