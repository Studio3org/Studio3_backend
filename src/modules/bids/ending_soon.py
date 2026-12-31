"""Ending soon (BACKEND_CHANGES B61): an hour before an auction closes, its top bidder hears
once: "Tide closes in 1 hour. You're the top bidder at $1,200." The type is
`auction_ending_soon`, under Auctions in Settings (the app's switch already says "ending soon").

A job every five minutes picks live auctions closing between five minutes and an hour from
now. Whoever leads hears, unless they were already told about this auction: the check is the
notification itself (same person, type and piece, since the auction opened), so no column is
needed and a second run, or a redelivered job, sends nothing new. A soft close that hands the
lead to someone else in the last hour tells the new leader too; that is the point of it.

Beat is a single instance and the task expires before the next tick, so two runs never
overlap; at worst a crash between the check and the send loses one notice, never doubles it.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from src.shared.config.database import SessionLocal
from src.shared.models.auction import AUCTION_LIVE, Auction
from src.shared.models.notification import Notification
from src.shared.models.piece import Piece
from src.shared.models.user import User
from src.shared.utils.logger import get_logger

logger = get_logger(__name__)

AUCTION_ENDING_SOON = "auction_ending_soon"
AHEAD = timedelta(hours=1)
# Under five minutes out the closing notice is about to arrive anyway.
TOO_LATE = timedelta(minutes=5)


def money(cents: int) -> str:
    """"$1,200", or "$1,200.50" when there are cents."""
    dollars, rest = divmod(int(cents), 100)
    return f"${dollars:,}" if rest == 0 else f"${dollars:,}.{rest:02d}"


def when_phrase(closes_at: datetime, now: datetime) -> str:
    """"in 1 hour" from 50 minutes out (the job runs every five), else "in 12 minutes"."""
    minutes = max(1, round((closes_at - now).total_seconds() / 60))
    if minutes >= 50:
        return "in 1 hour"
    return f"in {minutes} {'minute' if minutes == 1 else 'minutes'}"


def ending_soon_message(title: str, amount_cents: int, closes_at: datetime, now: datetime) -> str:
    return f"{title} closes {when_phrase(closes_at, now)}. You're the top bidder at {money(amount_cents)}."


def due_auctions_query(now: datetime):
    return (
        select(Auction)
        .where(
            Auction.status == AUCTION_LIVE,
            Auction.closes_at > now + TOO_LATE,
            Auction.closes_at <= now + AHEAD,
        )
        .order_by(Auction.closes_at)
    )


def already_told_query(user_id, auction):
    """Whether this person heard about this auction already. Only since it opened: a piece
    relisted after a no-sale is a new auction, with a new hour."""
    since = auction.opens_at or auction.created_at
    conditions = [
        Notification.user_id == user_id,
        Notification.type == AUCTION_ENDING_SOON,
        Notification.target_id == auction.piece_id,
    ]
    if since is not None:
        conditions.append(Notification.created_at >= since)
    return select(exists().where(*conditions))


def notify(db: Session, auction, now: datetime) -> bool:
    """Tell the leader of one auction, once. True when a notice went out."""
    from src.modules.bids import bid_dao
    from src.modules.notifications import notifications_dao

    highest = bid_dao.get_highest_bid(db, auction.id)
    if highest is None:
        return False
    user = db.get(User, highest.bidder_id)
    if user is None or user.deleted_at is not None:
        return False
    if db.execute(already_told_query(highest.bidder_id, auction)).scalar():
        return False
    piece = db.get(Piece, auction.piece_id)
    title = piece.title if piece is not None else "Your piece"
    try:
        notifications_dao.create_and_push(
            db,
            user_id=highest.bidder_id,
            type=AUCTION_ENDING_SOON,
            target_type="piece",
            target_id=auction.piece_id,
            payload={
                "pieceTitle": title,
                "amountCents": highest.amount_cents,
                "closesAt": auction.closes_at.isoformat(),
            },
            title="Ending soon",
            body=ending_soon_message(title, highest.amount_cents, auction.closes_at, now),
        )
        return True
    except Exception:
        db.rollback()
        logger.exception("Ending-soon notice failed for auction %s", auction.id)
        return False


def send_ending_soon(db: Optional[Session] = None, now: Optional[datetime] = None) -> int:
    """Every auction closing within the hour: its leader hears once. Returns how many did."""
    own = db is None
    db = db or SessionLocal()
    try:
        now = now or datetime.now(timezone.utc)
        sent = 0
        for auction in list(db.execute(due_auctions_query(now)).scalars()):
            if notify(db, auction, now):
                sent += 1
        return sent
    finally:
        if own:
            db.close()
