"""Chat controller — general-purpose 1:1 direct messages (Instagram-style requests)."""
import base64
import uuid
from datetime import datetime

from flask import request, g
from sqlalchemy import select

from src.shared.config.database import SessionLocal
from src.shared.moderation.text_filter import ensure_clean
from src.shared.utils.app_error import AppError
from src.shared.utils.ids import parse_uuid
from src.shared.realtime.socketio_instance import socketio
from src.modules.user.user_dao import get_user_by_id
from src.modules.auth.auth_dao import find_user_by_username
from src.modules.chat import chat_dao, presence
from src.modules.notifications import notifications_dao
from src.modules.social import social_dao
from src.modules.social import block_dao


def _broadcast_new_message(conversation_id, recipient_id, message_dict):
    """Also emit over Socket.IO so a message sent via this REST endpoint reaches an already
    -open thread / inbox in real time, same as one sent via the `message:send` socket event."""
    payload = dict(message_dict)
    payload["conversationId"] = str(conversation_id)
    socketio.emit("message:new", payload, room=f"conversation:{conversation_id}")
    socketio.emit("message:new", payload, room=f"user:{recipient_id}")


def _broadcast_conversation_read(conversation_id, reader_id, other_id, read_at):
    payload = {
        "conversationId": str(conversation_id),
        "readerId": str(reader_id),
        "readAt": read_at.isoformat(),
    }
    socketio.emit("conversation:read", payload, room=f"conversation:{conversation_id}")
    socketio.emit("conversation:read", payload, room=f"user:{other_id}")


def _encode_cursor(created_at, item_id) -> str:
    raw = f"{created_at.isoformat()}|{item_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str):
    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode()
        ts_str, id_str = raw.split("|", 1)
        return datetime.fromisoformat(ts_str), uuid.UUID(id_str)
    except Exception:
        return None


def _require_participant(conversation, user_id):
    if not conversation or (conversation.participant_one_id != user_id and conversation.participant_two_id != user_id):
        raise AppError("Conversation not found.", 404)


def search_users():
    query = (request.args.get("q") or "").strip()
    if not query:
        return {"items": []}, 200
    limit = min(int(request.args.get("limit", 20)), 50)
    db = SessionLocal()
    try:
        me_id = uuid.UUID(g.user["id"]) if getattr(g, "user", None) else None
        users = chat_dao.search_users(db, me_id, query, limit=limit)
        items = [
            {"username": u.username, "name": u.name, "profilePhotoUrl": u.image}
            for u in users
        ]
        return {"items": items}, 200
    finally:
        db.close()


def find_with_user(username: str):
    """Look up an existing open/pending conversation with `username` (compose reuse)."""
    other_username = (username or "").strip()
    if not other_username:
        raise AppError("username is required.", 400)
    db = SessionLocal()
    try:
        me_id = uuid.UUID(g.user["id"])
        other = find_user_by_username(db, other_username)
        if not other or other.id == me_id:
            return {"conversation": None}, 200
        if block_dao.is_blocked_either_way(db, me_id, other.id):
            return {"conversation": None}, 200
        existing = chat_dao.get_conversation_between(db, me_id, other.id)
        if not existing or existing.status == "closed":
            return {"conversation": None}, 200
        last_msg = chat_dao.list_messages(db, existing.id, limit=1)
        preview = chat_dao.message_preview(last_msg[0] if last_msg else None)
        last_sender = last_msg[0].sender_id if last_msg else None
        return {
            "conversation": chat_dao.conversation_to_inbox_dict(
                existing, me_id, other, preview, last_sender_id=last_sender,
                piece=chat_dao.piece_summary(db, existing),
            )
        }, 200
    finally:
        db.close()


def _inbox_items(db, conversations, me_id) -> list[dict]:
    """Messages rows: the other person, the last message, unread / muted, the piece.

    A few queries for the whole page (people, last messages, pieces), not a few per row: a
    page of 20 chats was ~60 round trips to the database one after another."""
    other_ids = {c.id: chat_dao.other_participant_id(c, me_id) for c in conversations}
    people = chat_dao.users_by_ids(db, other_ids.values())
    last = chat_dao.last_messages(db, other_ids.keys())
    pieces = chat_dao.piece_summaries(db, conversations)
    # Who is active, for accepted chats only (one Redis round trip for the page).
    active = presence.status(
        other_ids[c.id] for c in conversations
        if c.status == "open" and chat_dao.can_reach(people.get(other_ids[c.id]))
    )
    items = []
    for conversation in conversations:
        last_msg = last.get(conversation.id)
        item = chat_dao.conversation_to_inbox_dict(
            conversation, me_id, people.get(other_ids[conversation.id]),
            chat_dao.message_preview(last_msg),
            last_sender_id=last_msg.sender_id if last_msg else None,
            piece=pieces.get(conversation.id),
        )
        state = active.get(str(other_ids[conversation.id]))
        if state and isinstance(item.get("otherParty"), dict):
            item["otherParty"].update(_presence_fields(state))
        items.append(item)
    return items


def _presence_fields(state: dict) -> dict:
    return {"online": bool(state.get("online")), "lastActiveAt": state.get("lastActiveAt")}


def list_inbox():
    cursor = request.args.get("cursor")
    limit = min(int(request.args.get("limit", 20)), 50)
    db = SessionLocal()
    try:
        me_id = uuid.UUID(g.user["id"])
        before = _decode_cursor(cursor) if cursor else None
        conversations = chat_dao.list_inbox(db, me_id, limit=limit + 1, before=before)
        has_more = len(conversations) > limit
        conversations = conversations[:limit]
        items = _inbox_items(db, conversations, me_id)
        next_cursor = (
            _encode_cursor(conversations[-1].last_message_at, conversations[-1].id)
            if has_more and conversations
            else None
        )
        return {"items": items, "nextCursor": next_cursor}, 200
    finally:
        db.close()


SEARCH_MAX_LENGTH = 100


def search_inbox():
    """"Search messages" (`NotifMessages`, B10): the inbox's conversations whose other person's
    name or handle, or any message, contains `q`. Rows are the inbox's plus `matchPreview`: the
    newest matching message, cut so the match shows (null when only the name matched). Newest
    first, paged like the inbox."""
    query = (request.args.get("q") or "").strip()
    if len(query) > SEARCH_MAX_LENGTH:
        raise AppError(f"Search is limited to {SEARCH_MAX_LENGTH} characters.", 400)
    if not query:
        return {"items": [], "nextCursor": None}, 200
    cursor = request.args.get("cursor")
    limit = min(int(request.args.get("limit", 20)), 50)
    db = SessionLocal()
    try:
        me_id = uuid.UUID(g.user["id"])
        before = _decode_cursor(cursor) if cursor else None
        conversations = chat_dao.search_inbox(db, me_id, query, limit=limit + 1, before=before)
        has_more = len(conversations) > limit
        conversations = conversations[:limit]
        items = _inbox_items(db, conversations, me_id)
        for conversation, item in zip(conversations, items):
            match = chat_dao.newest_match(db, conversation.id, query)
            item["matchPreview"] = chat_dao.match_preview(match.body, query) if match else None
        next_cursor = (
            _encode_cursor(conversations[-1].last_message_at, conversations[-1].id)
            if has_more and conversations
            else None
        )
        return {"items": items, "nextCursor": next_cursor}, 200
    finally:
        db.close()


def list_requests():
    cursor = request.args.get("cursor")
    limit = min(int(request.args.get("limit", 20)), 50)
    db = SessionLocal()
    try:
        me_id = uuid.UUID(g.user["id"])
        before = _decode_cursor(cursor) if cursor else None
        conversations = chat_dao.list_requests(db, me_id, limit=limit + 1, before=before)
        has_more = len(conversations) > limit
        conversations = conversations[:limit]
        items = _inbox_items(db, conversations, me_id)
        next_cursor = (
            _encode_cursor(conversations[-1].last_message_at, conversations[-1].id)
            if has_more and conversations
            else None
        )
        return {"items": items, "nextCursor": next_cursor}, 200
    finally:
        db.close()


def _other_party_stats(db, me_id, other_id) -> tuple[int, int, bool]:
    """Followers, pieces, and whether I follow them: one round trip, not three."""
    from src.modules.pieces.pieces_dao import user_pieces_count_query

    followers, pieces, following = db.execute(
        select(
            social_dao.followers_count_query(other_id).scalar_subquery(),
            user_pieces_count_query(other_id).scalar_subquery(),
            social_dao.follows_query(me_id, other_id).exists(),
        )
    ).one()
    return followers, pieces, bool(following)


def get_thread(conversation_id: str):
    """Opening a chat. Everything is read first and the read mark is written last: the commit
    expires every loaded row, so reading after it went back to the database for each again.
    The people (the senders and the other person) come in one query, their numbers in one."""
    cursor = request.args.get("cursor")
    limit = min(int(request.args.get("limit", 50)), 100)
    db = SessionLocal()
    try:
        me_id = uuid.UUID(g.user["id"])
        conversation = chat_dao.get_conversation(db, parse_uuid(conversation_id, "Conversation not found."))
        _require_participant(conversation, me_id)
        before = datetime.fromisoformat(cursor) if cursor else None
        messages = chat_dao.list_messages(db, conversation.id, limit=limit + 1, before=before)
        has_more = len(messages) > limit
        messages = messages[:limit]
        other_id = chat_dao.other_participant_id(conversation, me_id)
        people = chat_dao.users_by_ids(db, {m.sender_id for m in messages} | {other_id})
        items = [chat_dao.message_to_dict(m, people.get(m.sender_id)) for m in messages]
        next_cursor = messages[-1].created_at.isoformat() if has_more and messages else None
        other_user = people.get(other_id)
        other_party = None
        other_read = chat_dao.other_party_read_at(conversation, me_id)
        if other_user:
            followers, pieces, following = _other_party_stats(db, me_id, other_user.id)
            reachable = chat_dao.can_reach(other_user)
            other_party = {
                "id": str(other_user.id),
                **chat_dao.person_fields(other_user),
                "followersCount": followers,
                "piecesCount": pieces,
                "isFollowing": following,
                # False while their account is hidden: the composer is replaced (18 Dec 2026).
                "canMessage": reachable,
                # "Active now" / "Active 5m ago": only once the chat is accepted (18 Dec 2026).
                **_presence_fields(
                    presence.for_conversation(conversation, other_user.id) if reachable else {}
                ),
            }
        body = {
            "id": str(conversation.id),
            "otherParty": other_party,
            "otherPartyReadAt": other_read.isoformat() if other_read else None,
            "status": conversation.status,
            "muted": chat_dao.is_muted_for(conversation, me_id),
            "piece": chat_dao.piece_summary(db, conversation),
            "messages": {"items": items, "nextCursor": next_cursor},
        }
        conversation_uuid = conversation.id
        read_at = chat_dao.mark_read(db, conversation, me_id)
        _broadcast_conversation_read(conversation_uuid, me_id, other_id, read_at)
        return body, 200
    finally:
        db.close()


def unread_count():
    db = SessionLocal()
    try:
        me_id = uuid.UUID(g.user["id"])
        return {"count": chat_dao.count_unread_inbox(db, me_id)}, 200
    finally:
        db.close()


def _notify_new_message(db, conversation_id, recipient_id, sender, text, is_new_thread, media=None):
    # Instagram-style: phone push + Chats unread badge only — no in-app Notifications row.
    # Muted by the recipient (B8): the message arrives, no alert.
    conversation = chat_dao.get_conversation(db, conversation_id)
    if conversation is not None and chat_dao.is_muted_for(conversation, recipient_id):
        return
    notifications_dao.push_only(
        db,
        user_id=recipient_id,
        type="message",
        title="New message request" if is_new_thread else "New message",
        body=f"{sender.name}: {chat_dao.push_text(text, media)}",
        push_data={
            "type": "message",
            "conversationId": str(conversation_id),
        },
    )


def start_conversation():
    body = request.get_json() or {}
    other_username = (body.get("username") or "").strip()
    message_text = (body.get("message") or "").strip()
    media = chat_dao.message_media(body)
    if not other_username or (not message_text and not media["image_url"] and not media["video_url"]):
        raise AppError("username and message (or imageUrl or videoUrl) are required.", 400)
    # Filtered before it is sent (App Store guideline 1.2).
    ensure_clean(message_text, "message")
    # Started from a piece page (B9): the chat remembers the piece.
    piece_id = None
    if body.get("pieceId"):
        try:
            piece_id = uuid.UUID(str(body["pieceId"]))
        except ValueError:
            raise AppError("pieceId is not valid.", 400) from None
    db = SessionLocal()
    try:
        me = get_user_by_id(db, uuid.UUID(g.user["id"]))
        other = find_user_by_username(db, other_username)
        if not other:
            raise AppError("User not found.", 404)
        if other.id == me.id:
            raise AppError("Cannot message yourself.", 400)
        if block_dao.is_blocked_either_way(db, me.id, other.id):
            raise AppError("User not found.", 404)
        chat_dao.check_video_is_theirs(me.username, media)

        other_follows_me = social_dao.user_follows(db, other.id, me.id)

        if other.message_permission == "no_one":
            raise AppError("This user isn't accepting messages right now.", 403)
        if other.message_permission == "following" and not other_follows_me:
            raise AppError("This user only accepts messages from people they follow.", 403)

        existing = chat_dao.get_conversation_between(db, me.id, other.id)
        if existing and existing.status != "closed":
            message = chat_dao.create_message(db, existing, me.id, message_text or None, **media)
            _notify_new_message(db, existing.id, other.id, me, message_text, is_new_thread=False, media=media)
            _broadcast_new_message(existing.id, other.id, chat_dao.message_to_dict(message, me))
            return {"id": str(existing.id), "reused": True}, 200

        # Instagram-style requests: if the recipient doesn't already follow the sender, the
        # thread starts "pending" (recipient's Requests folder) until they accept or reply.
        # A previously-closed thread between the same pair is reopened (a unique constraint on
        # the participant pair means we can never create a second row for the same two people).
        initial_status = "open" if other_follows_me else "pending"
        if existing:
            existing.status = initial_status
            conversation = existing
        else:
            conversation = chat_dao.create_conversation(db, me.id, other.id, status=initial_status)
        # Only a chat being started (or a closed one started again) takes the piece; a chat
        # already under way keeps what it began with.
        piece = chat_dao.piece_for_new_chat(db, piece_id, me.id, other.id)
        if piece is not None and conversation.piece_id is None:
            conversation.piece_id = piece.id
        message = chat_dao.create_message(
            db, conversation, me.id, message_text[:2000] if message_text else None, **media
        )
        _notify_new_message(
            db, conversation.id, other.id, me, message_text,
            is_new_thread=(initial_status == "pending"), media=media,
        )
        _broadcast_new_message(conversation.id, other.id, chat_dao.message_to_dict(message, me))
        return {"id": str(conversation.id), "reused": False, "status": conversation.status}, 201
    finally:
        db.close()


def send_message(conversation_id: str):
    body = request.get_json() or {}
    text = (body.get("body") or "").strip() or None
    media = chat_dao.message_media(body)
    if not text and not media["image_url"] and not media["video_url"]:
        raise AppError("body, imageUrl or videoUrl is required.", 400)
    ensure_clean(text, "body")
    db = SessionLocal()
    try:
        me_id = uuid.UUID(g.user["id"])
        conversation = chat_dao.get_conversation(db, parse_uuid(conversation_id, "Conversation not found."))
        _require_participant(conversation, me_id)
        if conversation.status == "closed":
            raise AppError("This conversation is closed.", 400)
        if conversation.status == "pending" and chat_dao.initiator_id(db, conversation) != me_id:
            # The recipient replying to a pending request implicitly accepts it (matches
            # Instagram). The sender following up on their own request must not.
            chat_dao.accept_conversation(db, conversation)
        other_id = chat_dao.other_participant_id(conversation, me_id)
        if not chat_dao.can_reach(get_user_by_id(db, other_id)):
            raise AppError("This account isn't available right now.", 403)
        sender = get_user_by_id(db, me_id)
        chat_dao.check_video_is_theirs(sender.username, media)
        message = chat_dao.create_message(db, conversation, me_id, text[:2000] if text else None, **media)
        _notify_new_message(db, conversation.id, other_id, sender, text, is_new_thread=False, media=media)
        message_dict = chat_dao.message_to_dict(message, sender)
        _broadcast_new_message(conversation.id, other_id, message_dict)
        return message_dict, 201
    finally:
        db.close()


def accept(conversation_id: str):
    db = SessionLocal()
    try:
        me_id = uuid.UUID(g.user["id"])
        conversation = chat_dao.get_conversation(db, parse_uuid(conversation_id, "Conversation not found."))
        _require_participant(conversation, me_id)
        if conversation.status == "pending" and chat_dao.initiator_id(db, conversation) == me_id:
            raise AppError("Only the person you messaged can accept this request.", 403)
        if conversation.status != "pending":
            raise AppError(f"Cannot accept a conversation in status '{conversation.status}'.", 400)
        chat_dao.accept_conversation(db, conversation)
        return {"status": "open"}, 200
    finally:
        db.close()


def decline(conversation_id: str):
    db = SessionLocal()
    try:
        me_id = uuid.UUID(g.user["id"])
        conversation = chat_dao.get_conversation(db, parse_uuid(conversation_id, "Conversation not found."))
        _require_participant(conversation, me_id)
        if conversation.status == "pending" and chat_dao.initiator_id(db, conversation) == me_id:
            raise AppError("Only the person you messaged can decline this request.", 403)
        if conversation.status != "pending":
            raise AppError(f"Cannot decline a conversation in status '{conversation.status}'.", 400)
        chat_dao.decline_conversation(db, conversation)
        return {"status": "closed"}, 200
    finally:
        db.close()


def set_mute(conversation_id: str):
    """`PATCH /api/conversations/<id>/mute` `{"muted": bool}` — for the caller only (B8)."""
    body = request.get_json() or {}
    muted = body.get("muted")
    if not isinstance(muted, bool):
        raise AppError("muted must be true or false.", 400)
    db = SessionLocal()
    try:
        me_id = uuid.UUID(g.user["id"])
        conversation = chat_dao.get_conversation(db, parse_uuid(conversation_id, "Conversation not found."))
        _require_participant(conversation, me_id)
        return {"muted": chat_dao.set_muted(db, conversation, me_id, muted)}, 200
    finally:
        db.close()


def mark_read(conversation_id: str):
    db = SessionLocal()
    try:
        me_id = uuid.UUID(g.user["id"])
        conversation = chat_dao.get_conversation(db, parse_uuid(conversation_id, "Conversation not found."))
        _require_participant(conversation, me_id)
        read_at = chat_dao.mark_read(db, conversation, me_id)
        other_id = chat_dao.other_participant_id(conversation, me_id)
        _broadcast_conversation_read(conversation.id, me_id, other_id, read_at)
        return {"read": True, "readAt": read_at.isoformat()}, 200
    finally:
        db.close()
