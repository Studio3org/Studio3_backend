"""Day 30: delete an account for good (the old immediate delete, now run by the daily job).

The User row itself is anonymized rather than hard-deleted: orders.buyer_id/seller_id would
cascade-delete on a real DELETE, erasing the *other* party's order history along with it.
Anything that belongs to this user alone (pieces, Scenes, hosted events without tickets) is
removed. A piece already sold/reserved is left: it is the buyer's order history now.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from src.shared.models.user import User


def purge_account(db: Session, user: User) -> None:
    """Delete everything the account owns and anonymize the row. Commits."""
    from src.modules.pieces import pieces_dao, piece_state, listing_service
    from src.modules.posts import posts_dao
    from src.modules.events import events_dao, event_state, lineup_service, rsvp_service
    from src.modules.bids.auction_cancellation import REASON_SELLER_DEACTIVATED
    from src.shared.models.event import EVENT_PUBLISHED, EVENT_CANCELLED
    from sqlalchemy import delete, or_
    from src.shared.models.social import Comment, Like, Save, Collection, Follow
    from src.shared.models.block import Block
    from src.shared.models.device import Device
    from src.shared.models.notification import Notification
    from src.shared.models import audit
    from src.shared.models.audit import ACTOR_USER
    from src.modules.admin import audit_service
    from src.modules.user import account_hiding, account_rules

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
    user.name = "Deleted user"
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
    db.commit()

