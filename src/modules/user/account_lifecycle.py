"""Leaving and coming back: deactivate, delete with 30 days to change your mind, restore.

Plan: "Account deactivation and deletion plan" (approved 18 Dec 2026).

* **Deactivate** hides the account until the person logs in again. Once a week at most.
* **Delete** hides it now; on day 30 the daily job deletes it for good (account_purge.py).
  Logging in before then and tapping Keep account restores it.
* Both first ask `account_rules.deletion_blockers`: nothing may be left in progress.
* Leaving takes listings down (as selling off does). A seller's for-sale pieces are recorded,
  so coming back can offer to put exactly those back on sale.
* Nothing is erased while hidden; `account_hiding` keeps it out of sight. Restoring lifts the
  hiding and everything is back as it was.
"""
from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.modules.user import account_hiding as hiding
from src.shared.models.piece import Piece
from src.shared.models.user import User
from src.shared.utils.app_error import AppError
from src.shared.utils.logger import get_logger

logger = get_logger(__name__)

DELETE_AFTER_DAYS = 30
DEACTIVATE_EVERY_DAYS = 7
RESTORE_GRANT_SECONDS = 15 * 60

LEAVE_REASONS = ("not_using", "privacy", "too_many_notifications", "other")

MODE_DEACTIVATE = "deactivate"
MODE_DELETE = "delete"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _date(d: datetime) -> str:
    return f"{d.day} {d:%b %Y}"


def next_deactivation_at(user: User) -> Optional[datetime]:
    """When this account may deactivate again, or None if it may now."""
    if not user.deactivated_at:
        return None
    at = user.deactivated_at + timedelta(days=DEACTIVATE_EVERY_DAYS)
    return at if at > _now() else None


def _for_sale_pieces(db: Session, user: User) -> tuple[list[str], list[str]]:
    """What is on sale right now: fixed-price pieces, and auctions (which can't come back)."""
    rows = db.execute(
        select(Piece.id, Piece.listing_type).where(
            Piece.user_id == user.id,
            Piece.is_for_sale.is_(True),
            Piece.status == "live",
            Piece.deleted_at.is_(None),
        )
    ).all()
    fixed = [str(pid) for pid, kind in rows if kind != "auction"]
    auctions = [str(pid) for pid, kind in rows if kind == "auction"]
    return fixed, auctions


def leave(db: Session, user: User, mode: str, reason: Optional[str] = None) -> dict:
    """Deactivate or schedule deletion. The caller has checked the password."""
    from src.modules.admin import audit_service
    from src.modules.bids.auction_cancellation import REASON_SELLER_DEACTIVATED
    from src.modules.pieces import listing_service
    from src.modules.sessions.refresh_token_dao import revoke_all_for_user
    from src.modules.sessions.session_service import delete_all_sessions_for_user
    from src.modules.user import account_rules
    from src.shared.models import audit
    from src.shared.models.audit import ACTOR_USER

    if mode not in (MODE_DEACTIVATE, MODE_DELETE):
        raise AppError("Choose deactivate or delete.", 400)
    if reason is not None and reason not in LEAVE_REASONS:
        reason = "other"
    if user.hidden_at is not None or user.deleted_at is not None:
        raise AppError("This account is already deactivated or being deleted.", 409)
    if mode == MODE_DEACTIVATE:
        again = next_deactivation_at(user)
        if again is not None:
            raise AppError(f"You can deactivate your account once a week. Try again on {_date(again)}.", 429)

    account_rules.require_deletable(db, user)

    if user.seller_enabled:
        fixed, auctions = _for_sale_pieces(db, user)
        user.seller_return = {"pieceIds": fixed, "auctionPieceIds": auctions}
    else:
        user.seller_return = None
    listing_service.delist_all_for_seller(db, user.id, reason=REASON_SELLER_DEACTIVATED)

    now = _now()
    user.hidden_at = now
    user.leave_reason = reason
    if mode == MODE_DEACTIVATE:
        user.account_state = hiding.DEACTIVATED
        user.deactivated_at = now
        user.deletion_scheduled_for = None
        action = audit.AUDIT_ACCOUNT_DEACTIVATED
    else:
        user.account_state = hiding.DELETION_SCHEDULED
        user.deletion_scheduled_for = now + timedelta(days=DELETE_AFTER_DAYS)
        action = audit.AUDIT_ACCOUNT_DELETION_REQUESTED
    audit_service.record(
        db, action, actor=user, actor_type=ACTOR_USER, subject_type="user", subject_id=user.id,
        detail={"reason": reason} if reason else None, commit=False,
    )
    db.commit()

    revoke_all_for_user(db, user.id)
    delete_all_sessions_for_user(str(user.id))
    _email_left(user, mode)
    logger.info("Account %s left: %s", user.id, user.account_state)
    return state_dict(user)


def restore(db: Session, user: User) -> dict:
    """Lift the hiding: a deactivated account logging in, or Keep account."""
    from src.modules.admin import audit_service
    from src.shared.models import audit
    from src.shared.models.audit import ACTOR_USER

    if user.hidden_at is None:
        return state_dict(user)
    was = user.account_state
    user.hidden_at = None
    user.account_state = hiding.ACTIVE
    user.deletion_scheduled_for = None
    audit_service.record(
        db, audit.AUDIT_ACCOUNT_RESTORED, actor=user, actor_type=ACTOR_USER,
        subject_type="user", subject_id=user.id, detail={"was": was}, commit=False,
    )
    db.commit()
    logger.info("Account %s restored (was %s)", user.id, was)
    return {**state_dict(user), "restoredFrom": was}


def state_dict(user: User) -> dict:
    """What the app needs to know about the account's state (also in the user payload)."""
    sr = user.seller_return or None
    seller_return = None
    if sr is not None and user.hidden_at is None:
        seller_return = {
            "pieces": len(sr.get("pieceIds") or []),
            "auctions": len(sr.get("auctionPieceIds") or []),
        }
    again = next_deactivation_at(user)
    return {
        "accountState": user.account_state or hiding.ACTIVE,
        "deletionScheduledFor": user.deletion_scheduled_for.isoformat() if user.deletion_scheduled_for else None,
        "canDeactivateAt": again.isoformat() if again else None,
        "sellerReturn": seller_return,
    }


# --- sellers coming back -----------------------------------------------------------------------

def seller_return_pieces(db: Session, user: User) -> list[Piece]:
    """The fixed-price pieces that were for sale when they left and can go back on sale now."""
    ids = [uuid.UUID(i) for i in ((user.seller_return or {}).get("pieceIds") or [])]
    if not ids:
        return []
    return list(
        db.execute(
            select(Piece).where(
                Piece.id.in_(ids), Piece.user_id == user.id, Piece.status == "delisted",
                Piece.deleted_at.is_(None), Piece.price_cents.is_not(None),
            ).order_by(Piece.created_at.desc())
        ).scalars()
    )


def answer_seller_return(db: Session, user: User, keep_selling: bool, relist: bool) -> dict:
    """"Keep selling?" then "Put your pieces back on sale?" (plan: Sellers coming back)."""
    from src.modules.pieces import piece_state

    if user.seller_return is None:
        return {"relisted": 0, "sellerEnabled": user.seller_enabled}
    relisted = 0
    if not keep_selling:
        user.seller_enabled = False
    elif relist:
        if not user.stripe_payouts_enabled:
            raise AppError("Finish payout setup before putting pieces back on sale.", 403)
        for piece in seller_return_pieces(db, user):
            piece_state.transition_piece(db, piece, piece_state.LIVE, reason="seller_returned", commit=False)
            piece.is_for_sale = True
            relisted += 1
    user.seller_return = None
    db.commit()
    return {"relisted": relisted, "sellerEnabled": user.seller_enabled}


# --- coming back to an account waiting to be deleted ---------------------------------------------

def _grant_key(token: str) -> str:
    return "account_restore:" + hashlib.sha256(token.encode()).hexdigest()


def issue_restore_grant(user: User) -> str:
    """Logging in to an account waiting to be deleted signs nobody in: it hands the app this
    token for the Keep account screen. Single use, 15 minutes."""
    from src.shared.config.redis_client import get_redis_client

    token = secrets.token_urlsafe(32)
    get_redis_client().set(_grant_key(token), str(user.id), ex=RESTORE_GRANT_SECONDS)
    return token


def spend_restore_grant(token: str) -> Optional[uuid.UUID]:
    from src.shared.config.redis_client import get_redis_client

    if not token:
        return None
    r = get_redis_client()
    key = _grant_key(token)
    raw = r.get(key)
    if not raw:
        return None
    r.delete(key)
    try:
        return uuid.UUID(raw.decode() if isinstance(raw, bytes) else raw)
    except ValueError:
        return None


# --- emails -------------------------------------------------------------------------------------

def _html(title: str, lines: list[str]) -> str:
    body = "".join(f"<p>{line}</p>" for line in lines)
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>"
        f"{title}</title></head><body style='font-family: sans-serif; padding: 20px;'>"
        f"<h2>{title}</h2>{body}<p>The Studio 3 team</p></body></html>"
    )


def _email_left(user: User, mode: str) -> None:
    from src.shared.notification.email_service import send_account_email

    try:
        if mode == MODE_DEACTIVATE:
            send_account_email(user.email, "Your Studio 3 account is deactivated", _html(
                "Your account is deactivated",
                ["Your profile, pieces and Scenes are hidden until you log back in.",
                 "To come back, just log in. Everything will be as you left it."],
            ))
        else:
            when = _date(user.deletion_scheduled_for)
            send_account_email(user.email, "Your Studio 3 account will be deleted", _html(
                "Your account will be deleted",
                [f"Your account is hidden now and will be deleted for good on {when}.",
                 "Changed your mind? Log in before then and tap Keep account."],
            ))
    except Exception as e:  # never let an email undo leaving
        logger.warning("Leave email for %s failed: %s", user.id, e)
