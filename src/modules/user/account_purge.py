"""Day 30: delete an account for good (plan: "Day 30: permanent deletion", 18 Dec 2026).

`run_due` is the daily job (Celery `accounts.delete_due`):

1. Three days before: an email, "Your account will be deleted on ...".
2. On day 30: the blockers are checked again. A buyer can still open a dispute while the
   account is hidden; if anything is pending the deletion waits, the account stays hidden,
   admin sees it under Needs attention, and the job tries again the next day.
3. Otherwise `purge_account` deletes it, then `finish` cleans up outside the database: the
   Stripe payout account (closed only with nothing left in it), the Stripe customer and the
   media files. Whatever fails is kept in `purge_pending`, listed in admin and retried daily;
   a failure never stops the deletion itself.

The User row itself is anonymized rather than hard-deleted: orders.buyer_id/seller_id would
cascade-delete on a real DELETE, erasing the *other* party's order history along with it.
Anything that belongs to this user alone (pieces, Scenes, hosted events without tickets) is
removed. A piece already sold/reserved is left: it is the buyer's order history now. Orders,
payments, refunds and payouts keep the real name as it was at purchase; everywhere else the
account reads "Deleted account".
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import delete, exists, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.shared.models.user import User
from src.shared.utils.logger import get_logger

logger = get_logger(__name__)

DELETED_NAME = "Deleted account"
REMIND_DAYS_BEFORE = 3


def purge_account(db: Session, user: User) -> dict:
    """Delete everything the account owns and anonymize the row. Commits. Returns what is left
    to do outside the database, for `finish`."""
    from src.modules.pieces import pieces_dao, piece_state, listing_service
    from src.modules.posts import posts_dao
    from src.modules.events import events_dao, event_state, lineup_service, rsvp_service
    from src.modules.bids.auction_cancellation import REASON_SELLER_DEACTIVATED
    from src.shared.models.event import EVENT_PUBLISHED, EVENT_CANCELLED
    from src.shared.models.social import Comment, Like, Save, Collection, Follow
    from src.shared.models.block import Block
    from src.shared.models.device import Device
    from src.shared.models.notification import Notification
    from src.shared.models import audit
    from src.shared.models.audit import ACTOR_USER
    from src.modules.admin import audit_service
    from src.modules.user import account_hiding, account_rules

    from src.shared.models.address import Address

    # Read before anything changes: the media folder is named after the username.
    pending = {"mediaPrefix": f"{user.username.lower()}/"} if user.username else {}
    if user.stripe_account_id:
        pending["stripeAccount"] = user.stripe_account_id
    if user.stripe_customer_id:
        pending["stripeCustomer"] = user.stripe_customer_id

    listing_service.delist_all_for_seller(db, user.id, reason=REASON_SELLER_DEACTIVATED)

    # Everything left with this user's name on it that isn't tangled up in someone
    # else's order history comes down for real, not just re-labeled.
    for piece in pieces_dao.list_user_pieces(db, user.id, include_drafts=True):
        if piece.status in (piece_state.DRAFT, piece_state.LIVE, piece_state.DELISTED):
            pieces_dao.delete_piece(db, piece)

    for post in posts_dao.list_user_posts(db, user.id, include_drafts=True):
        posts_dao.delete_post(db, post)

    for event in events_dao.list_for_host(db, user.id, viewer_id=user.id):
        if account_rules.event_has_tickets(db, event.id):
            # Buyers' tickets and receipts point at it: it stays, under the anonymized
            # host. (An upcoming one with tickets blocks leaving.)
            continue
        event_title = event.title
        was_published = event.status == EVENT_PUBLISHED
        if was_published:
            event_state.transition_event(
                db, event, EVENT_CANCELLED, reason="host_deleted", commit=False
            )
            event.cancellation_reason = "Host deleted their account"
            lineup_service.cancel_lineup(db, event, "event_deleted", commit=False)
            db.commit()
            rsvp_service.notify_attendees(
                db, event,
                type="event_cancelled",
                title="Event cancelled",
                body=f'"{event_title}" has been removed because its host deleted their account.',
            )
        events_dao.delete_event(db, event)

    # The account's own social footprint goes too (Google Play's account-deletion policy:
    # deleting an account deletes the data associated with it) — comments, likes, saves,
    # collections (their items cascade), follows and blocks in either direction, push
    # devices, and notifications it received or triggered (their payloads carry its name).
    # Messages stay, anonymized, because they're part of the other person's conversation.
    db.execute(delete(Comment).where(Comment.user_id == user.id))
    db.execute(delete(Like).where(Like.user_id == user.id))
    db.execute(delete(Save).where(Save.user_id == user.id))
    db.execute(delete(Collection).where(Collection.user_id == user.id))
    db.execute(delete(Follow).where(or_(Follow.follower_id == user.id, Follow.following_id == user.id)))
    db.execute(delete(Block).where(or_(Block.blocker_id == user.id, Block.blocked_id == user.id)))
    db.execute(delete(Device).where(Device.user_id == user.id))
    db.execute(
        delete(Notification).where(
            or_(Notification.user_id == user.id, Notification.actor_id == user.id)
        )
    )

    # Orders keep the name this person had (tax records, refunds), not "Deleted account".
    from src.shared.models.order import Order
    from sqlalchemy import update

    label = f"{user.name} (@{user.username})" if user.name else f"@{user.username}"
    db.execute(update(Order).where(Order.buyer_id == user.id).values(buyer_name_snapshot=label))
    db.execute(update(Order).where(Order.seller_id == user.id).values(seller_name_snapshot=label))

    # Saved addresses, the studio pickup address too: orders keep their own copy.
    user.pickup_address_id = None
    db.flush()
    db.execute(delete(Address).where(Address.user_id == user.id))
    # Pieces and Scenes go for good, not just marked deleted (with their likes, saves,
    # comments and collection entries); one with an order or an auction behind it stays
    # marked deleted, because other people's records point at it.
    _hard_delete_content(db, user.id)

    # Recorded here, before a single field below is overwritten: audit_service reads
    # user.name/user.username *now* to build actor_label, and there is no later point at
    # which those still say who this really was. commit=False folds it into the same
    # transaction as the anonymization that follows, so the two can never disagree about
    # whether this account was actually deleted.
    audit_service.record(
        db, audit.AUDIT_ACCOUNT_DELETED,
        actor=user, actor_type=ACTOR_USER,
        subject_type="user", subject_id=user.id,
        commit=False,
    )

    anon = f"deleted_{user.id.hex[:12]}"
    user.username = anon
    user.email = f"{anon}@deleted.studio-3.co"
    user.name = DELETED_NAME
    user.password = None
    user.image = None
    user.cover_photo_url = None
    user.bio = None
    user.location = None
    user.phone = None
    user.latitude = None
    user.longitude = None
    user.seller_enabled = False
    user.website = None
    user.instagram = None
    user.twitter = None
    user.tags = None
    user.taste_preferences = None
    user.deleted_at = datetime.now(timezone.utc)
    user.account_state = account_hiding.DELETED
    user.hidden_at = None
    user.deletion_scheduled_for = None
    user.seller_return = None
    user.stripe_payouts_enabled = False
    user.purge_pending = pending or None
    user.purge_finished_at = None if pending else datetime.now(timezone.utc)
    db.commit()
    return pending



def _hard_delete_content(db: Session, user_id: uuid.UUID) -> None:
    from src.shared.models.auction import Auction
    from src.shared.models.order import OrderItem
    from src.shared.models.piece import Piece
    from src.shared.models.post import Post
    from src.shared.models.social import CollectionItem, Comment, Like, Save

    db.commit()
    pieces = db.execute(
        select(Piece.id).where(
            Piece.user_id == user_id, Piece.status == "deleted",
            ~exists().where(OrderItem.piece_id == Piece.id),
            ~exists().where(Auction.piece_id == Piece.id),
        )
    ).scalars().all()
    posts = db.execute(select(Post.id).where(Post.user_id == user_id)).scalars().all()
    for kind, model, ids in (("piece", Piece, pieces), ("post", Post, posts)):
        for item_id in ids:
            try:
                with db.begin_nested():
                    for social in (Like, Save, Comment, CollectionItem):
                        db.execute(delete(social).where(social.target_type == kind, social.target_id == item_id))
                    db.execute(delete(model).where(model.id == item_id))
            except IntegrityError:
                logger.info("Kept %s %s marked deleted: other records point at it", kind, item_id)
    db.commit()


# --- outside the database ----------------------------------------------------------------------

def finish(db: Session, user: User) -> dict:
    """Close the Stripe payout account, delete the Stripe customer and the media files. Each
    step that fails stays in `purge_pending` for tomorrow. Returns what is still pending."""
    pending = dict(user.purge_pending or {})
    errors = {}
    if pending.get("stripeAccount"):
        problem = _close_payout_account(pending["stripeAccount"])
        if problem:
            errors["stripeAccount"] = problem
        else:
            pending.pop("stripeAccount")
            user.stripe_account_id = None
    if pending.get("stripeCustomer"):
        problem = _delete_customer(pending["stripeCustomer"])
        if problem:
            errors["stripeCustomer"] = problem
        else:
            pending.pop("stripeCustomer")
            user.stripe_customer_id = None
    if pending.get("mediaPrefix"):
        problem = _delete_media(db, user, pending["mediaPrefix"])
        if problem:
            errors["mediaPrefix"] = problem
        else:
            pending.pop("mediaPrefix")
    for key in [k for k in pending if k.endswith("Error")]:
        pending.pop(key)
    for key, problem in errors.items():
        pending[f"{key}Error"] = problem[:300]
    user.purge_pending = pending or None
    if not pending:
        user.purge_finished_at = datetime.now(timezone.utc)
    db.commit()
    return pending


def _close_payout_account(account_id: str) -> Optional[str]:
    """None when closed; otherwise why not. Never closes an account with money in it."""
    from src.shared.config.stripe_client import get_stripe, get_stripe_v2, stripe_configured

    if not stripe_configured():
        return "Stripe is not configured"
    try:
        stripe = get_stripe()
        balance = stripe.Balance.retrieve(stripe_account=account_id)
        left = sum(b["amount"] for b in list(balance["available"]) + list(balance["pending"]))
        if left:
            return f"{left / 100:.2f} still in the Stripe balance"
        payouts = stripe.Payout.list(stripe_account=account_id, limit=20)
        if any(p["status"] in ("pending", "in_transit") for p in payouts["data"]):
            return "A payout to the bank is still on its way"
        try:
            # Accounts v2 (recipient configuration), as artists are created since Sep 2026.
            get_stripe_v2().v2.core.accounts.close(account_id, {"applied_configurations": ["recipient"]})
        except Exception as v2_error:  # an account made the v1 way
            try:
                stripe.Account.delete(account_id)
            except Exception:
                raise v2_error from None
        return None
    except Exception as e:
        logger.warning("Could not close Stripe account %s: %s", account_id, e)
        return f"Stripe: {e}"


def _delete_customer(customer_id: str) -> Optional[str]:
    from src.shared.config.stripe_client import get_stripe, stripe_configured

    if not stripe_configured():
        return "Stripe is not configured"
    try:
        get_stripe().Customer.delete(customer_id)
        return None
    except Exception as e:
        if "No such customer" in str(e):
            return None
        logger.warning("Could not delete Stripe customer %s: %s", customer_id, e)
        return f"Stripe: {e}"


def _kept_media_keys(db: Session, user: User) -> list[str]:
    """Files other people still see: photos in their chats, pieces they bought, events they
    have tickets for. Everything else in the folder goes."""
    from src.shared.models.chat import ChatMessage
    from src.shared.models.event import Event
    from src.shared.models.piece import Piece
    from src.shared.models.piece_media import PieceMedia
    from src.shared.storage.s3_service import _key_for_url

    urls = []
    for row in db.execute(
        select(ChatMessage.image_url, ChatMessage.video_url, ChatMessage.thumbnail_url)
        .where(ChatMessage.sender_id == user.id)
    ).all():
        urls.extend(row)
    kept_pieces = select(Piece.id).where(Piece.user_id == user.id, Piece.deleted_at.is_(None))
    urls.extend(db.execute(select(Piece.media_url).where(Piece.id.in_(kept_pieces))).scalars())
    urls.extend(db.execute(select(PieceMedia.media_url).where(PieceMedia.piece_id.in_(kept_pieces))).scalars())
    urls.extend(db.execute(select(Event.cover_media_url).where(Event.host_id == user.id)).scalars())
    keys = []
    for url in urls:
        key = _key_for_url(url)
        if key:
            keys.append(key)
    return keys


def _delete_media(db: Session, user: User, prefix: str) -> Optional[str]:
    from src.shared.storage.s3_client import get_bucket, get_s3_client, s3_configured

    if not s3_configured():
        return None  # local development: nothing in S3
    keep = _kept_media_keys(db, user)
    # A kept photo's small versions ("<name>@480-....jpg") stay with it.
    stems = tuple(k.rsplit(".", 1)[0] + "@" for k in keep)
    try:
        client, bucket = get_s3_client(), get_bucket()
        doomed = []
        for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if key in keep or key.startswith(stems):
                    continue
                doomed.append({"Key": key})
        for i in range(0, len(doomed), 1000):
            client.delete_objects(Bucket=bucket, Delete={"Objects": doomed[i:i + 1000], "Quiet": True})
        logger.info("Deleted %d media files under %s", len(doomed), prefix)
        return None
    except Exception as e:
        logger.warning("Could not delete media under %s: %s", prefix, e)
        return f"S3: {e}"


# --- the daily job ------------------------------------------------------------------------------

def _due(db: Session, now: datetime) -> list[User]:
    from src.modules.user.account_hiding import DELETION_SCHEDULED

    return list(db.execute(
        select(User).where(
            User.account_state == DELETION_SCHEDULED, User.hidden_at.is_not(None),
            User.deletion_scheduled_for <= now,
        )
    ).scalars())


def run_due(db: Optional[Session] = None, now: Optional[datetime] = None) -> dict:
    """Remind, delete what is due, and retry what is left. Safe to run more than once."""
    from src.modules.user import account_rules
    from src.modules.user.account_hiding import DELETION_SCHEDULED
    from src.shared.config.database import SessionLocal

    own = db is None
    db = db or SessionLocal()
    now = now or datetime.now(timezone.utc)
    done = {"reminded": 0, "deleted": 0, "held": 0, "finished": 0}
    try:
        for user in db.execute(
            select(User).where(
                User.account_state == DELETION_SCHEDULED, User.hidden_at.is_not(None),
                User.deletion_reminded_at.is_(None),
                User.deletion_scheduled_for > now,
                User.deletion_scheduled_for <= now + timedelta(days=REMIND_DAYS_BEFORE),
            )
        ).scalars():
            _email(user.email, "Your Studio 3 account will be deleted in 3 days", [
                f"Your account will be deleted for good on {_date(user.deletion_scheduled_for)}.",
                "Changed your mind? Log in before then and tap Keep account.",
            ])
            user.deletion_reminded_at = now
            db.commit()
            done["reminded"] += 1

        for user in _due(db, now):
            if account_rules.deletion_blockers(db, user):
                done["held"] += 1
                logger.warning("Deletion of %s held: something is still in progress", user.id)
                continue
            email = user.email
            try:
                purge_account(db, user)
            except Exception:
                db.rollback()
                logger.exception("Deleting account %s failed; trying again tomorrow", user.id)
                continue
            done["deleted"] += 1
            _email(email, "Your Studio 3 account has been deleted", [
                "Your account and its content have been deleted, as you asked 30 days ago.",
                "Thank you for being part of Studio 3.",
            ])

        for user in db.execute(select(User).where(User.purge_pending.is_not(None))).scalars():
            if not finish(db, user):
                done["finished"] += 1
    finally:
        if own:
            db.close()
    logger.info("Account deletions: %s", done)
    return done


def held_or_pending(db: Session, now: Optional[datetime] = None) -> list[dict]:
    """Admin, Needs attention: deletions waiting on something, and clean-ups left to retry."""
    from src.modules.user import account_rules

    now = now or datetime.now(timezone.utc)
    rows = []
    for user in _due(db, now):
        blockers = account_rules.deletion_blockers(db, user)
        if blockers:
            rows.append({
                "userId": str(user.id), "username": user.username, "name": user.name,
                "kind": "deletion_held",
                "since": user.deletion_scheduled_for.isoformat(),
                "detail": "; ".join(b["message"] for b in blockers),
            })
    for user in db.execute(
        select(User).where(User.purge_pending.is_not(None), User.deleted_at.is_not(None))
    ).scalars():
        pending = user.purge_pending or {}
        rows.append({
            "userId": str(user.id), "username": user.username, "name": user.name,
            "kind": "cleanup_pending",
            "since": user.deleted_at.isoformat(),
            "detail": "; ".join(
                pending.get(f"{k}Error") or {"stripeAccount": "Stripe payout account still open",
                                              "stripeCustomer": "Stripe customer not deleted yet",
                                              "mediaPrefix": "Media files not deleted yet"}[k]
                for k in ("stripeAccount", "stripeCustomer", "mediaPrefix") if pending.get(k)
            ),
        })
    return rows


def _date(d: datetime) -> str:
    return f"{d.day} {d:%b %Y}"


def _email(to: str, subject: str, lines: list[str]) -> None:
    from src.modules.user.account_lifecycle import _html
    from src.shared.notification.email_service import send_account_email

    try:
        send_account_email(to, subject, _html(subject, lines))
    except Exception as e:
        logger.warning("Account email to %s failed: %s", to, e)
