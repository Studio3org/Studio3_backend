"""`EvCancelled`: what a ticket holder is told comes back on a cancelled event
(event_changes.viewer_cancellation). No database: a stand-in session answers the three reads in
order (the viewer's orders, the cancellation's refunds, the orders with a voided ticket), and
every statement is compiled for Postgres."""
import uuid
from types import SimpleNamespace as NS

from sqlalchemy.dialects import postgresql

from src.modules.events import event_changes


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return self

    def __iter__(self):
        return iter(self.rows)

    def all(self):
        return self.rows


class _Db:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.statements = []

    def execute(self, stmt):
        self.statements.append(str(stmt.compile(dialect=postgresql.dialect())))
        return _Rows(self.answers.pop(0))


def _order(status, total, refunded=0):
    return NS(id=uuid.uuid4(), status=status, total_cents=total, refunded_cents=refunded)


def _cancelled():
    return NS(id=uuid.uuid4(), status="cancelled")


def test_pending_and_finished_refunds_add_up_and_an_earlier_one_of_the_buyers_does_not():
    waiting = _order("paid", 5412)                      # its refund job hasn't run yet
    done = _order("refunded", 2000, refunded=2000)      # the job ran: a host refund row
    theirs = _order("refunded", 1000, refunded=1000)    # refunded by the buyer before the cancel
    db = _Db([waiting, done, theirs], [(done.id, 2000)], [waiting.id])

    assert event_changes.viewer_cancellation(db, _cancelled(), uuid.uuid4()) == {
        "refundCents": 7412, "free": False}
    assert len(db.statements) == 3


def test_a_free_spot_comes_back_as_free_with_nothing_to_refund():
    spot = _order("cancelled", 0)
    db = _Db([spot], [], [spot.id])

    assert event_changes.viewer_cancellation(db, _cancelled(), uuid.uuid4()) == {
        "refundCents": 0, "free": True}


def test_someone_who_held_nothing_gets_nothing():
    assert event_changes.viewer_cancellation(_Db([]), _cancelled(), uuid.uuid4()) is None
    # An order called off before it was paid never admitted anyone.
    unpaid = _order("cancelled", 2500)
    assert event_changes.viewer_cancellation(_Db([unpaid], [], []), _cancelled(), uuid.uuid4()) is None


def test_only_a_cancelled_event_and_a_signed_in_viewer_are_asked():
    db = _Db()
    assert event_changes.viewer_cancellation(db, NS(id=uuid.uuid4(), status="published"), uuid.uuid4()) is None
    assert event_changes.viewer_cancellation(db, _cancelled(), None) is None
    assert db.statements == []
