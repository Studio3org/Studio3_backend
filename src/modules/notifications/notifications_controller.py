"""Notifications controller."""
import uuid
from datetime import datetime, timezone

from flask import request, g
from sqlalchemy import select

from src.shared.config.database import SessionLocal
from src.shared.models.user import User
from src.shared.utils.app_error import AppError
from src.shared.utils.ids import parse_uuid
from src.modules.notifications import notifications_dao


def list_for_me():
    cursor = request.args.get("cursor")
    limit = min(int(request.args.get("limit", 20)), 50)
    db = SessionLocal()
    try:
        user_id = uuid.UUID(g.user["id"])
        before = datetime.fromisoformat(cursor) if cursor else None
        notifications = notifications_dao.list_notifications(db, user_id, limit=limit + 1, before=before)
        has_more = len(notifications) > limit
        notifications = notifications[:limit]
        actor_ids = {n.actor_id for n in notifications if n.actor_id}
        actors = {}
        if actor_ids:
            actors = {u.id: u for u in db.execute(select(User).where(User.id.in_(actor_ids))).scalars()}
        items = [
            notifications_dao.notification_to_dict(n, actors.get(n.actor_id)) for n in notifications
        ]
        next_cursor = notifications[-1].created_at.isoformat() if has_more and notifications else None
        return {"items": items, "nextCursor": next_cursor}, 200
    finally:
        db.close()


def mark_read(notification_id: str):
    db = SessionLocal()
    try:
        user_id = uuid.UUID(g.user["id"])
        ok = notifications_dao.mark_read(db, user_id, parse_uuid(notification_id, "Notification not found."))
        if not ok:
            raise AppError("Notification not found.", 404)
        return {"read": True}, 200
    finally:
        db.close()


def _before_param():
    """`{"before": <ISO time>}`: only what was created by then. Missing means everything;
    a value that is not a time is a 400."""
    body = request.get_json(silent=True) or {}
    raw = body.get("before") if isinstance(body, dict) else None
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise AppError("before must be an ISO time.", 400)
    try:
        before = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise AppError("before must be an ISO time.", 400) from None
    return before if before.tzinfo else before.replace(tzinfo=timezone.utc)


def mark_all_read():
    db = SessionLocal()
    try:
        user_id = uuid.UUID(g.user["id"])
        count = notifications_dao.mark_all_read(db, user_id, before=_before_param())
        return {"markedRead": count}, 200
    finally:
        db.close()


def unread_count():
    db = SessionLocal()
    try:
        user_id = uuid.UUID(g.user["id"])
        count = notifications_dao.count_unread(db, user_id)
        return {"count": count}, 200
    finally:
        db.close()
