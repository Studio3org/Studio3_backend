"""Posts controller."""
import uuid
from typing import Optional

from flask import request, g
from sqlalchemy import select

from src.shared.config.database import SessionLocal
from src.shared.models.user import User
from src.shared.storage.s3_service import validate_user_media_url
from src.shared.moderation.text_filter import ensure_clean_fields
from src.shared.utils.app_error import AppError
from src.shared.utils.ids import parse_uuid
from src.modules.auth.auth_dao import find_user_by_username
from src.modules.user.user_dao import get_user_by_id
from src.modules.pieces.pieces_dao import get_piece, piece_to_dict
from src.modules.posts.posts_dao import (
    create_post,
    delete_post,
    get_post,
    list_user_posts,
    list_related_posts,
    list_saved_posts,
    post_to_dict,
)
from src.modules.posts import post_extras
from src.modules.social import social_dao
from src.modules.user import drafts

# Photos in one Scene (B33): the viewer's dots.
MAX_SCENE_PHOTOS = 10


# Text other people read (App Store guideline 1.2: filtered before it is posted).
_TEXT_FIELDS = ("caption", "location")


def create():
    body = request.get_json() or {}
    if body.get("isForSale") or body.get("priceCents"):
        raise AppError("Posts cannot be listed for sale.", 400)
    ensure_clean_fields(body, _TEXT_FIELDS)
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        media_type = (body.get("mediaType") or "image").strip().lower()
        if media_type not in ("image", "video"):
            raise AppError("mediaType must be image or video.", 400)
        media_urls = _scene_photos(body, media_type)
        media_url = media_urls[0] if media_urls else body.get("mediaUrl")
        if not media_url:
            raise AppError("mediaUrl is required.", 400)
        for url in media_urls or [media_url]:
            validate_user_media_url(user.username, url)
        is_draft = body.get("status") == "draft"
        linked_ids = _resolve_linked_pieces(db, user, body)
        is_process = body["isProcess"] if "isProcess" in body else False
        post = create_post(
            db,
            user_id=user.id,
            media_url=media_url,
            media_type=media_type,
            caption=body.get("caption"),
            location=body.get("location"),
            media_aspect_ratio=body.get("mediaAspectRatio"),
            thumbnail_url=body.get("thumbnailUrl"),
            is_process=bool(is_process),
            linked_piece_id=linked_ids[0] if linked_ids else None,
            linked_piece_ids=linked_ids or None,
            media_urls=media_urls if len(media_urls) > 1 else None,
            draft_step=drafts.step_from(body) if is_draft else None,
            status="draft" if is_draft else "live",
        )
        result = post_to_dict(post)
        # Posted straight away: followers hear about the Scene (B12). A draft waits.
        if post.status == "live":
            from src.modules.notifications import watchers

            watchers.artist_posted(db, user.id, "scene", post.id)
        return result, 201
    finally:
        db.close()


def _scene_photos(body, media_type: str) -> list[str]:
    """`mediaUrls`: a photo Scene's photos in order (B33). Empty when the body sends none."""
    if "mediaUrls" not in body:
        return []
    raw = body.get("mediaUrls") or []
    if not isinstance(raw, list) or not all(isinstance(u, str) and u for u in raw):
        raise AppError("mediaUrls must be a list of links.", 400)
    if len(raw) > 1 and media_type != "image":
        raise AppError("Only a photo Scene can have several photos.", 400)
    if len(raw) > MAX_SCENE_PHOTOS:
        raise AppError(f"A Scene can have up to {MAX_SCENE_PHOTOS} photos.", 400)
    return list(raw)


def _resolve_linked_pieces(db, user, body) -> list[uuid.UUID]:
    """The pieces a Scene links to, from `linkedPieceIds` (ordered list) or the older
    single `linkedPieceId`. Each must be one of the poster's own pieces."""
    if "linkedPieceIds" in body:
        raw = body.get("linkedPieceIds") or []
        if not isinstance(raw, list):
            raise AppError("linkedPieceIds must be a list.", 400)
    else:
        raw = [body["linkedPieceId"]] if body.get("linkedPieceId") else []
    ids: list[uuid.UUID] = []
    for value in raw:
        try:
            piece = get_piece(db, uuid.UUID(str(value)))
        except ValueError:
            raise AppError("Linked piece not found.", 404) from None
        if not piece or piece.user_id != user.id:
            raise AppError("Linked piece not found.", 404)
        if piece.id not in ids:
            ids.append(piece.id)
    return ids


def enrich_post_dict(db, post, viewer_id: Optional[uuid.UUID]) -> dict:
    base = post_to_dict(post)
    author = get_user_by_id(db, post.user_id)
    base["author"] = {
        "username": author.username,
        "name": author.name,
        "profilePhotoUrl": author.image,
        "isFollowing": social_dao.user_follows(db, viewer_id, author.id) if viewer_id else False,
    }
    post_extras.set_like_count(base, post.user_id, viewer_id, social_dao.count_likes(db, "post", post.id))
    base["commentCount"] = social_dao.count_comments(db, "post", post.id)
    base["isLiked"] = social_dao.user_liked(db, "post", post.id, viewer_id) if viewer_id else False
    base["isSaved"] = social_dao.user_saved(db, "post", post.id, viewer_id) if viewer_id else False
    # The save count and every linked piece (B33).
    post_extras.add_to(db, [(post, base)], viewer_id)
    if post.linked_piece_id:
        piece = get_piece(db, post.linked_piece_id)
        base["piece"] = piece_to_dict(piece) if piece else None
        if piece:
            # The linked piece's auction too (BACKEND_CHANGES B21).
            from src.modules.bids import auction_list_fields

            auction_list_fields.add_to(db, [(piece, base["piece"])])
    else:
        base["piece"] = None
    return base


def get_detail(post_id: str, viewer_id: Optional[uuid.UUID] = None):
    db = SessionLocal()
    try:
        post = get_post(db, parse_uuid(post_id, "Post not found."))
        if not post:
            raise AppError("Post not found.", 404)
        return enrich_post_dict(db, post, viewer_id), 200
    finally:
        db.close()


def patch(post_id: str):
    body = request.get_json() or {}
    ensure_clean_fields(body, _TEXT_FIELDS)
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        post = get_post(db, parse_uuid(post_id, "Post not found."))
        if not post or post.user_id != user.id:
            raise AppError("Post not found.", 404)
        was_draft = post.status == "draft"
        if "caption" in body:
            post.caption = body["caption"]
        if "location" in body:
            post.location = body["location"]
        if "status" in body:
            post.status = body["status"]
        if "commentsOff" in body:
            if not isinstance(body["commentsOff"], bool):
                raise AppError("commentsOff must be true or false.", 400)
            post.comments_off = body["commentsOff"]
        # A draft's step and a failed publish (B33); going live clears them.
        drafts.apply_fields(post, body)
        drafts.clear_when_live(post)
        if "linkedPieceId" in body or "linkedPieceIds" in body:
            linked_ids = _resolve_linked_pieces(db, user, body)
            post.linked_piece_id = linked_ids[0] if linked_ids else None
            post.linked_piece_ids = linked_ids or None
        db.commit()
        db.refresh(post)
        result = post_to_dict(post)
        if was_draft and post.status == "live":
            from src.modules.notifications import watchers

            watchers.artist_posted(db, user.id, "scene", post.id)
        return result, 200
    finally:
        db.close()


def delete(post_id: str):
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        post = get_post(db, parse_uuid(post_id, "Post not found."))
        if not post or post.user_id != user.id:
            raise AppError("Post not found.", 404)
        delete_post(db, post)
        return {"deleted": True}, 200
    finally:
        db.close()


def list_for_user(username: str):
    db = SessionLocal()
    try:
        user = find_user_by_username(db, username.lower())
        if not user:
            raise AppError("User not found.", 404)
        viewer_id = uuid.UUID(g.user["id"]) if getattr(g, "user", None) else None
        if not social_dao.can_view_content(db, user, viewer_id):
            raise AppError("This account is private.", 403)
        posts = list_user_posts(db, user.id, include_drafts=viewer_id == user.id)
        # The counts the Scene viewer shows, as in the feed (B33).
        ids = [p.id for p in posts]
        comments = social_dao.batch_comment_counts(db, "post", ids)
        saved = social_dao.batch_user_saves(db, "post", ids, viewer_id)
        liked = social_dao.batch_user_likes(db, "post", ids, viewer_id)
        # Like counts only for the artist looking at their own Scenes (18 Dec 2026).
        likes = social_dao.batch_like_counts(db, "post", ids) if viewer_id == user.id else {}
        pairs = []
        for p in posts:
            d = post_to_dict(p)
            d["commentCount"] = comments.get(p.id, 0)
            d["isSaved"] = p.id in saved
            d["isLiked"] = p.id in liked
            post_extras.set_like_count(d, p.user_id, viewer_id, likes.get(p.id, 0))
            pairs.append((p, d))
        post_extras.add_to(db, pairs, viewer_id)
        return [d for _, d in pairs], 200
    finally:
        db.close()


def list_saved_for_me(user_id: uuid.UUID):
    """Lightweight saved-posts list — batched engagement, no linked-piece N+1."""
    db = SessionLocal()
    try:
        posts = list_saved_posts(db, user_id)
        if not posts:
            return [], 200

        post_ids = [p.id for p in posts]
        like_counts = social_dao.batch_like_counts(db, "post", post_ids)
        comment_counts = social_dao.batch_comment_counts(db, "post", post_ids)
        liked_ids = social_dao.batch_user_likes(db, "post", post_ids, user_id)
        author_ids = {p.user_id for p in posts}
        authors = {
            u.id: u
            for u in db.execute(select(User).where(User.id.in_(author_ids))).scalars()
        } if author_ids else {}

        pairs = []
        for post in posts:
            base = post_to_dict(post)
            author = authors.get(post.user_id)
            base["author"] = {
                "username": author.username if author else None,
                "name": author.name if author else None,
                "profilePhotoUrl": author.image if author else None,
                "isFollowing": False,
            }
            post_extras.set_like_count(base, post.user_id, user_id, like_counts.get(post.id, 0))
            base["commentCount"] = comment_counts.get(post.id, 0)
            base["isLiked"] = post.id in liked_ids
            base["isSaved"] = True
            base["piece"] = None
            pairs.append((post, base))
        # The save count and linked pieces, batched (B33).
        post_extras.add_to(db, pairs, user_id)
        return [d for _, d in pairs], 200
    finally:
        db.close()


def related_for_piece(piece_id: str):
    db = SessionLocal()
    try:
        posts = list_related_posts(db, parse_uuid(piece_id, "Piece not found."))
        return [post_to_dict(p) for p in posts], 200
    finally:
        db.close()
