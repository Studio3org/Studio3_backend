"""Collections controller."""
import uuid

from flask import request, g

from src.shared.config.database import SessionLocal
from src.shared.utils.app_error import AppError
from src.shared.utils.ids import parse_uuid
from src.modules.user.user_dao import get_user_by_id
from src.modules.pieces.pieces_dao import get_piece
from src.modules.posts.posts_dao import get_post
from src.modules.collections import collections_dao

# Events too (BACKEND_CHANGES B35): saving anything offers "Save to collection".
_VALID_TARGET_TYPES = ("piece", "post", "event")
_TYPES_MESSAGE = "targetType must be 'piece', 'post' or 'event'."


def _visible_event(event, viewer_id) -> bool:
    """An event goes in a folder once it is out (published, or since cancelled or over); a
    draft only for its host."""
    from src.shared.models.event import EVENT_DRAFT

    if event is None:
        return False
    return event.status != EVENT_DRAFT or event.host_id == viewer_id


def _get_target(db, target_type: str, target_id: uuid.UUID, viewer_id=None):
    if target_type == "piece":
        return get_piece(db, target_id)
    if target_type == "post":
        return get_post(db, target_id)
    if target_type == "event":
        from src.modules.events import events_dao

        event = events_dao.get_event(db, target_id)
        return event if _visible_event(event, viewer_id) else None
    return None


def _target_image(target_type: str, target) -> str | None:
    return target.cover_media_url if target_type == "event" else target.media_url


def _cover_dict(db, item) -> dict | None:
    if item is None:
        return None
    target = _get_target(db, item.target_type, item.target_id, viewer_id=_viewer())
    if not target:
        return None
    return {
        "targetType": item.target_type,
        "targetId": str(item.target_id),
        "mediaUrl": _target_image(item.target_type, target),
    }


def _viewer():
    try:
        return uuid.UUID(g.user["id"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def _collection_summary_dict(db, collection) -> dict:
    return {
        "id": str(collection.id),
        "name": collection.name,
        "createdAt": collection.created_at.isoformat(),
        "itemCount": collections_dao.count_items(db, collection.id),
        "cover": _cover_dict(db, collections_dao.most_recent_item(db, collection.id)),
    }


def _require_owned_collection(db, collection_id: uuid.UUID, user_id: uuid.UUID):
    collection = collections_dao.get_collection(db, collection_id)
    if not collection or collection.user_id != user_id:
        raise AppError("Collection not found.", 404)
    return collection


def list_for_me():
    db = SessionLocal()
    try:
        user_id = uuid.UUID(g.user["id"])
        collections = collections_dao.list_user_collections(db, user_id)
        return [_collection_summary_dict(db, c) for c in collections], 200
    finally:
        db.close()


def create():
    body = request.get_json() or {}
    name = (body.get("name") or "").strip()
    if not name:
        raise AppError("Collection name is required.", 400)
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        collection = collections_dao.create_collection(db, user.id, name[:120])
        return _collection_summary_dict(db, collection), 201
    finally:
        db.close()


def rename(collection_id: str):
    body = request.get_json() or {}
    name = (body.get("name") or "").strip()
    if not name:
        raise AppError("Collection name is required.", 400)
    db = SessionLocal()
    try:
        user_id = uuid.UUID(g.user["id"])
        collection = _require_owned_collection(db, parse_uuid(collection_id, "Collection not found."), user_id)
        collections_dao.rename_collection(db, collection, name[:120])
        return _collection_summary_dict(db, collection), 200
    finally:
        db.close()


def delete(collection_id: str):
    db = SessionLocal()
    try:
        user_id = uuid.UUID(g.user["id"])
        collection = _require_owned_collection(db, parse_uuid(collection_id, "Collection not found."), user_id)
        collections_dao.delete_collection(db, collection)
        return {"deleted": True}, 200
    finally:
        db.close()


def get_detail(collection_id: str):
    """Collection detail with batched engagement — avoids per-item enrich_* N+1."""
    from sqlalchemy import select

    from src.shared.models.user import User
    from src.modules.pieces.pieces_dao import piece_to_dict
    from src.modules.posts.posts_dao import post_to_dict
    from src.modules.social import social_dao

    db = SessionLocal()
    try:
        viewer_id = uuid.UUID(g.user["id"])
        collection = _require_owned_collection(db, parse_uuid(collection_id, "Collection not found."), viewer_id)
        items = collections_dao.list_items(db, collection.id)

        piece_ids = [i.target_id for i in items if i.target_type == "piece"]
        post_ids = [i.target_id for i in items if i.target_type == "post"]
        event_ids = [i.target_id for i in items if i.target_type == "event"]
        events_by_id = {}
        if event_ids:
            from src.shared.models.event import Event

            events_by_id = {
                e.id: e
                for e in db.execute(select(Event).where(Event.id.in_(event_ids))).scalars()
                if _visible_event(e, viewer_id)
            }
        pieces_by_id = {}
        posts_by_id = {}
        if piece_ids:
            from src.shared.models.piece import Piece
            pieces_by_id = {
                p.id: p
                for p in db.execute(
                    select(Piece).where(Piece.id.in_(piece_ids), Piece.deleted_at.is_(None))
                ).scalars()
            }
        if post_ids:
            from src.shared.models.post import Post
            posts_by_id = {
                p.id: p
                for p in db.execute(
                    select(Post).where(Post.id.in_(post_ids), Post.deleted_at.is_(None))
                ).scalars()
            }

        piece_like_counts = social_dao.batch_like_counts(db, "piece", list(pieces_by_id.keys()))
        post_like_counts = social_dao.batch_like_counts(db, "post", list(posts_by_id.keys()))
        piece_comment_counts = social_dao.batch_comment_counts(db, "piece", list(pieces_by_id.keys()))
        post_comment_counts = social_dao.batch_comment_counts(db, "post", list(posts_by_id.keys()))
        liked_pieces = social_dao.batch_user_likes(db, "piece", list(pieces_by_id.keys()), viewer_id)
        liked_posts = social_dao.batch_user_likes(db, "post", list(posts_by_id.keys()), viewer_id)
        saved_pieces = social_dao.batch_user_saves(db, "piece", list(pieces_by_id.keys()), viewer_id)
        saved_posts = social_dao.batch_user_saves(db, "post", list(posts_by_id.keys()), viewer_id)

        author_ids = {p.user_id for p in pieces_by_id.values()} | {p.user_id for p in posts_by_id.values()}
        authors = {
            u.id: u for u in db.execute(select(User).where(User.id.in_(author_ids))).scalars()
        } if author_ids else {}
        following_authors = social_dao.batch_accepted_following(db, viewer_id, list(author_ids))

        def _author(user_id):
            author = authors.get(user_id)
            if not author:
                return None
            return {
                "username": author.username,
                "name": author.name,
                "profilePhotoUrl": author.image,
                "isFollowing": user_id in following_authors,
            }

        # Every event card at once (B54), not one by one in the loop below.
        from src.modules.events.events_controller import event_cards

        event_card_by_id = dict(zip(events_by_id, event_cards(db, events_by_id.values(), viewer_id)))

        enriched = []
        piece_dicts = []
        for item in items:
            if item.target_type == "event":
                # An older app skips a type it doesn't know (BACKEND_CHANGES B35).
                event = events_by_id.get(item.target_id)
                if not event:
                    continue
                d = dict(event_card_by_id[event.id])
                d["targetType"] = "event"
                enriched.append(d)
                continue
            if item.target_type == "piece":
                target = pieces_by_id.get(item.target_id)
                if not target:
                    continue
                d = piece_to_dict(target)
                piece_dicts.append((target, d))
                d["author"] = _author(target.user_id)
                d["likeCount"] = piece_like_counts.get(target.id, 0)
                d["commentCount"] = piece_comment_counts.get(target.id, 0)
                d["isLiked"] = target.id in liked_pieces
                d["isSaved"] = target.id in saved_pieces
                d["series"] = None
                d["relatedPosts"] = []
            else:
                target = posts_by_id.get(item.target_id)
                if not target:
                    continue
                d = post_to_dict(target)
                d["author"] = _author(target.user_id)
                from src.modules.posts import post_extras

                post_extras.set_like_count(d, target.user_id, viewer_id, post_like_counts.get(target.id, 0))
                d["commentCount"] = post_comment_counts.get(target.id, 0)
                d["isLiked"] = target.id in liked_posts
                d["isSaved"] = target.id in saved_posts
                d["piece"] = None
            d["targetType"] = item.target_type
            enriched.append(d)
        # Auction pieces carry their bid, bid count and end time (BACKEND_CHANGES B21).
        from src.modules.bids import auction_list_fields

        auction_list_fields.add_to(db, piece_dicts)

        return {
            "id": str(collection.id),
            "name": collection.name,
            "createdAt": collection.created_at.isoformat(),
            "itemCount": len(enriched),
            "items": enriched,
        }, 200
    finally:
        db.close()


def add_item(collection_id: str):
    body = request.get_json() or {}
    target_type = body.get("targetType")
    target_id = body.get("targetId")
    if target_type not in _VALID_TARGET_TYPES:
        raise AppError(_TYPES_MESSAGE, 400)
    if not target_id:
        raise AppError("targetId is required.", 400)
    db = SessionLocal()
    try:
        user_id = uuid.UUID(g.user["id"])
        collection = _require_owned_collection(db, parse_uuid(collection_id, "Collection not found."), user_id)
        try:
            tid = uuid.UUID(str(target_id))
        except ValueError:
            raise AppError(f"{target_type.capitalize()} not found.", 404) from None
        if not _get_target(db, target_type, tid, viewer_id=user_id):
            raise AppError(f"{target_type.capitalize()} not found.", 404)
        collections_dao.add_item(db, collection.id, target_type, tid)
        return {"added": True, "itemCount": collections_dao.count_items(db, collection.id)}, 200
    finally:
        db.close()


def remove_item(collection_id: str, target_type: str, target_id: str):
    if target_type not in _VALID_TARGET_TYPES:
        raise AppError(_TYPES_MESSAGE, 400)
    db = SessionLocal()
    try:
        user_id = uuid.UUID(g.user["id"])
        collection = _require_owned_collection(db, parse_uuid(collection_id, "Collection not found."), user_id)
        collections_dao.remove_item(
            db, collection.id, target_type,
            parse_uuid(target_id, f"{target_type.capitalize()} not found."),
        )
        return {"removed": True, "itemCount": collections_dao.count_items(db, collection.id)}, 200
    finally:
        db.close()
