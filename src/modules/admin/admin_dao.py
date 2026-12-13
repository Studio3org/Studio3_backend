"""Admin queries — cross-user reads the normal DAOs deliberately don't expose.

Milestone 1 covers the order list/detail the ops queue is built on; dispute resolution and
payout retry queries land with Milestone 5.
"""
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select, func
from sqlalchemy.orm import Session

from src.shared.models.order import Order, OrderItem
from src.shared.models.user import User
from src.shared.models.piece import Piece
from src.shared.models.payout import PAYOUT_BLOCKED, PAYOUT_TRANSFER_FAILED, Payout
from src.shared.models.shipment import Shipment
from src.shared.models.dispute import Dispute
from src.shared.models.ledger import LedgerEntry, LedgerTransaction, LedgerAccount


def list_orders(
    db: Session, status: Optional[str] = None, limit: int = 50, offset: int = 0
) -> list[Order]:
    q = select(Order)
    if status:
        q = q.where(Order.status == status)
    return list(
        db.execute(q.order_by(Order.created_at.desc()).limit(limit).offset(offset)).scalars().all()
    )


def count_orders(db: Session, status: Optional[str] = None) -> int:
    q = select(func.count(Order.id))
    if status:
        q = q.where(Order.status == status)
    return db.execute(q).scalar_one()


def count_by_status(db: Session) -> dict:
    rows = db.execute(select(Order.status, func.count(Order.id)).group_by(Order.status)).all()
    return {status: count for status, count in rows}


def get_order_full(db: Session, order_id: uuid.UUID) -> Optional[dict]:
    """Everything the ops team needs on one screen: the order, both parties, the artwork,
    and the shipment/payout/dispute plus the ledger entries that explain where the money is.
    """
    order = db.get(Order, order_id)
    if not order:
        return None

    items = list(db.execute(select(OrderItem).where(OrderItem.order_id == order.id)).scalars().all())
    pieces = [db.get(Piece, i.piece_id) for i in items]

    return {
        "order": order,
        "buyer": db.get(User, order.buyer_id),
        "seller": db.get(User, order.seller_id),
        "items": items,
        "pieces": [p for p in pieces if p],
        "shipment": db.execute(
            select(Shipment).where(Shipment.order_id == order.id)
        ).scalar_one_or_none(),
        "payout": db.execute(
            select(Payout).where(Payout.order_id == order.id)
        ).scalar_one_or_none(),
        "dispute": db.execute(
            select(Dispute).where(Dispute.order_id == order.id)
        ).scalar_one_or_none(),
        "ledger": list_ledger_for_order(db, order.id),
    }


def list_disputes(db: Session, status: Optional[str] = "open") -> list[dict]:
    """Dispute queue. Joined with the order so the queue can show amounts at risk without
    an N+1 per row."""
    q = (
        select(Dispute, Order, Shipment)
        .join(Order, Order.id == Dispute.order_id)
        # The shipment carries the Convelio reference ops quotes in a damage claim.
        .outerjoin(Shipment, Shipment.order_id == Order.id)
    )
    if status:
        q = q.where(Dispute.status == status)
    rows = db.execute(q.order_by(Dispute.created_at.asc())).all()
    return [{"dispute": d, "order": o, "shipment": s} for d, o, s in rows]


def count_open_disputes(db: Session) -> int:
    return db.execute(
        select(func.count(Dispute.id)).where(Dispute.status == "open")
    ).scalar_one()


# Payout states that mean an artist is unpaid on a delivered order and nobody has
# decided what happens next.
ATTENTION_PAYOUT_STATUSES = (PAYOUT_TRANSFER_FAILED, PAYOUT_BLOCKED)


def list_failed_payouts(db: Session) -> list[dict]:
    """Payouts needing ops attention — a failed transfer means an artist is unpaid on a
    delivered order, so this is the other queue that must not go unwatched.

    Includes `blocked` as well as `transfer_failed`: blocked is the deliberate hold applied
    by a chargeback or an admin refund. It is not retryable, but it absolutely still needs a
    human to look at it, and filtering on transfer_failed alone hid it entirely.
    """
    rows = db.execute(
        select(Payout, Order, User)
        .join(Order, Order.id == Payout.order_id)
        .join(User, User.id == Payout.seller_id)
        .where(Payout.status.in_(ATTENTION_PAYOUT_STATUSES))
        .order_by(Payout.updated_at.desc())
    ).all()
    return [{"payout": p, "order": o, "seller": u} for p, o, u in rows]


# A refund still `pending` this long after it started is stuck, not in flight: the service
# records it, calls Stripe and settles it within one request.
STUCK_REFUND_AFTER = timedelta(minutes=15)


def list_failed_refunds(db: Session) -> list[dict]:
    """Refunds that did not go through at Stripe (or never finished), newest first.

    While one sits here the order's payout stays blocked, so the artist is not paid out of
    money the buyer may be getting back. An admin retries it from this list.
    """
    from src.shared.models.refund import REFUND_FAILED, REFUND_PENDING, Refund

    stuck_before = datetime.now(timezone.utc) - STUCK_REFUND_AFTER
    rows = db.execute(
        select(Refund, Order)
        .outerjoin(Order, Order.id == Refund.order_id)
        .where(
            (Refund.status == REFUND_FAILED)
            | ((Refund.status == REFUND_PENDING) & (Refund.updated_at < stuck_before))
        )
        .order_by(Refund.updated_at.desc())
    ).all()
    return [{"refund": r, "order": o} for r, o in rows]


def list_event_payouts_needing_attention(db: Session) -> list:
    """Host ticket payouts that failed (Phase 4), oldest first."""
    from src.shared.models.ticketing import EVENT_PAYOUT_FAILED, EventPayout

    return list(db.execute(
        select(EventPayout).where(EventPayout.status == EVENT_PAYOUT_FAILED)
        .order_by(EventPayout.created_at)
    ).scalars())


def list_shipments_needing_attention(db: Session) -> list:
    """Phase 8: Convelio bookings that failed or whose outcome is unknown, shipments
    Convelio put on hold or cancelled, and bookings still to cancel with Convelio because
    their order was cancelled (`provider_cancel_state = needed`). One that ops has marked
    cancelled with Convelio (`done`) is finished and leaves the list."""
    from src.shared.models.shipment import PROVIDER_CANCEL_DONE, PROVIDER_CANCEL_NEEDED, Shipment

    return list(db.execute(
        select(Shipment).where(
            (
                (Shipment.booking_state.in_(("failed", "unknown", "canceled")))
                | (Shipment.provider_status == "on_hold")
                | (Shipment.provider_cancel_state == PROVIDER_CANCEL_NEEDED)
            )
            & (
                Shipment.provider_cancel_state.is_(None)
                | (Shipment.provider_cancel_state != PROVIDER_CANCEL_DONE)
            )
        ).order_by(Shipment.updated_at.desc())
    ).scalars())


def list_open_host_debts(db: Session) -> list:
    from src.shared.models.ticketing import DEBT_OPEN, HostFeeDebt

    return list(db.execute(
        select(HostFeeDebt).where(HostFeeDebt.status == DEBT_OPEN).order_by(HostFeeDebt.created_at)
    ).scalars())


def count_failed_payouts(db: Session) -> int:
    return db.execute(
        select(func.count(Payout.id)).where(Payout.status.in_(ATTENTION_PAYOUT_STATUSES))
    ).scalar_one()


def list_ledger_for_order(db: Session, order_id: uuid.UUID) -> list[dict]:
    """Flat list of ledger entries for an order — the 'where did the money go' answer."""
    rows = db.execute(
        select(LedgerTransaction, LedgerEntry, LedgerAccount)
        .join(LedgerEntry, LedgerEntry.transaction_id == LedgerTransaction.id)
        .join(LedgerAccount, LedgerAccount.id == LedgerEntry.account_id)
        .where(LedgerTransaction.order_id == order_id)
        .order_by(LedgerTransaction.created_at, LedgerEntry.direction)
    ).all()
    return [
        {
            "transactionType": txn.type,
            "createdAt": txn.created_at,
            "account": account.type,
            "direction": entry.direction,
            "amountCents": entry.amount_cents,
        }
        for txn, entry, account in rows
    ]


# --- auctions -------------------------------------------------------------------------------
# Nothing in ops could see an auction until now. Six phases of money-moving auction work
# shipped with no queue to watch, so a winner whose card failed was visible only in a log
# line that Render discards within the day.

def list_auctions_needing_attention(db: Session) -> list[dict]:
    """Auctions that are stuck, in the order they are costing somebody.

    `awaiting_payment` first and deliberately: a winner's card failed and a clock is running
    — when it expires the piece passes to the next bidder. It is the one state where somebody
    is about to lose something they won, and the only one an operator can still change the
    outcome of.

    `needs_seller_action` follows: an auction that ended without a sale. Nobody is out of
    pocket, but a piece is sitting in limbo waiting on a human.
    """
    from src.shared.models.auction import (
        AUCTION_AWAITING_PAYMENT,
        AUCTION_NEEDS_SELLER_ACTION,
        Auction,
    )
    from src.shared.models.piece import Piece

    rows = db.execute(
        select(Auction, Piece, User)
        .join(Piece, Piece.id == Auction.piece_id)
        .join(User, User.id == Auction.seller_id)
        .where(Auction.status.in_((AUCTION_AWAITING_PAYMENT, AUCTION_NEEDS_SELLER_ACTION)))
        .order_by(
            # awaiting_payment sorts first because it is the one with a deadline on it.
            (Auction.status != AUCTION_AWAITING_PAYMENT),
            Auction.winner_deadline_at.asc().nulls_last(),
            Auction.closed_at.desc(),
        )
    ).all()
    return [{"auction": a, "piece": p, "seller": u} for a, p, u in rows]


def count_auctions_needing_attention(db: Session) -> int:
    from src.shared.models.auction import (
        AUCTION_AWAITING_PAYMENT,
        AUCTION_NEEDS_SELLER_ACTION,
        Auction,
    )

    return db.execute(
        select(func.count(Auction.id)).where(
            Auction.status.in_((AUCTION_AWAITING_PAYMENT, AUCTION_NEEDS_SELLER_ACTION))
        )
    ).scalar_one()


def list_live_auctions(db: Session) -> list[dict]:
    """What is running right now, soonest to close first.

    Includes the highest bid and the bid count, because the question an operator actually
    has during an event is "is anything about to close with money on it".
    """
    from src.shared.models.auction import AUCTION_CLOSING, AUCTION_LIVE, Auction
    from src.shared.models.bid import BID_ACTIVE, Bid
    from src.shared.models.piece import Piece

    rows = db.execute(
        select(
            Auction,
            Piece,
            User,
            func.count(Bid.id).filter(Bid.status == BID_ACTIVE).label("bid_count"),
            func.max(Bid.amount_cents).filter(Bid.status == BID_ACTIVE).label("high_bid"),
        )
        .join(Piece, Piece.id == Auction.piece_id)
        .join(User, User.id == Auction.seller_id)
        .outerjoin(Bid, Bid.auction_id == Auction.id)
        .where(Auction.status.in_((AUCTION_LIVE, AUCTION_CLOSING)))
        .group_by(Auction.id, Piece.id, User.id)
        .order_by(Auction.closes_at.asc().nulls_last())
    ).all()
    return [
        {"auction": a, "piece": p, "seller": u, "bidCount": n, "highBidCents": high}
        for a, p, u, n, high in rows
    ]


# --- events ---------------------------------------------------------------------------------

def list_events(db: Session, limit: int = 100) -> list[dict]:
    """Events with their headcount and how much of the bill is actually for sale.

    Ops cares about an event mainly as a container for money: how many works on it are
    selling, and how many people said they were coming.
    """
    from src.shared.models.event import (
        EVENT_CANCELLED,
        EVENT_DRAFT,
        Event,
        EventPiece,
        EventRsvp,
        SELLING_MODES,
    )

    rows = db.execute(
        select(
            Event,
            User,
            func.count(func.distinct(EventPiece.id))
            .filter(EventPiece.mode.in_(SELLING_MODES))
            .label("selling"),
            func.count(func.distinct(EventRsvp.id))
            .filter(EventRsvp.status == "going")
            .label("going"),
        )
        .join(User, User.id == Event.host_id)
        .outerjoin(EventPiece, EventPiece.event_id == Event.id)
        .outerjoin(EventRsvp, EventRsvp.event_id == Event.id)
        .where(Event.status.not_in((EVENT_DRAFT,)))
        .group_by(Event.id, User.id)
        .order_by(
            # Anything cancelled drops to the bottom; otherwise soonest first.
            (Event.status == EVENT_CANCELLED),
            Event.starts_at.asc(),
        )
        .limit(limit)
    ).all()
    return [
        {"event": e, "host": u, "sellingCount": selling, "goingCount": going}
        for e, u, selling, going in rows
    ]
