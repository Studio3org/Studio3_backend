"""Who is active in chat: "Active now" / "Active 5m ago" (18 Dec 2026).

Each live connection (one per device) is a member of the sorted set `presence:<user>`, scored
with the time it stops counting. The app pings every 30 seconds while connected; a connection
that stops pinging (the phone dropped it, or the server restarted before `disconnect` ran)
lapses on its own after `CONNECTION_GRACE_SECONDS`, so nobody is stuck "online". Closing the
app on one phone doesn't mark someone offline while another device is still connected.

`lastseen:<user>` keeps when they were last active, for "Active 5m ago". It lives in Redis
only: if Redis loses it, the line simply isn't shown until they are next active.

Status goes only to people someone has an accepted ("open") chat with. Strangers and pending
message requests never see it.
"""
import time
import uuid
from datetime import datetime, timezone
from typing import Iterable

from sqlalchemy import or_, select

from src.shared.config.redis_client import get_redis_client
from src.shared.models.chat import Conversation

CONNECTION_GRACE_SECONDS = 75
PING_EVERY_SECONDS = 30


def _set_key(user_id) -> str:
    return f"presence:{user_id}"


def _seen_key(user_id) -> str:
    return f"lastseen:{user_id}"


def touch(user_id, connection_id: str) -> None:
    """A connection opened or pinged: counted for another grace period, active now."""
    now = time.time()
    try:
        r = get_redis_client()
        pipe = r.pipeline()
        pipe.zadd(_set_key(user_id), {connection_id: now + CONNECTION_GRACE_SECONDS})
        pipe.expire(_set_key(user_id), CONNECTION_GRACE_SECONDS * 2)
        pipe.set(_seen_key(user_id), str(now))
        pipe.execute()
    except Exception:
        pass  # Presence is best-effort; never block the socket on Redis.


def drop(user_id, connection_id: str) -> bool:
    """A connection closed. Returns whether the user is still online on another device."""
    try:
        r = get_redis_client()
        pipe = r.pipeline()
        pipe.zrem(_set_key(user_id), connection_id)
        pipe.set(_seen_key(user_id), str(time.time()))
        pipe.execute()
        return is_online(user_id)
    except Exception:
        return False


def is_online(user_id) -> bool:
    return status([user_id]).get(str(user_id), {}).get("online", False)


def status(user_ids: Iterable) -> dict[str, dict]:
    """{user id: {"online": bool, "lastActiveAt": ISO time or None}} for each user."""
    ids = [str(u) for u in user_ids if u]
    if not ids:
        return {}
    now = time.time()
    try:
        r = get_redis_client()
        pipe = r.pipeline()
        for uid in ids:
            pipe.zremrangebyscore(_set_key(uid), "-inf", now)
            pipe.zcard(_set_key(uid))
            pipe.get(_seen_key(uid))
        results = pipe.execute()
    except Exception:
        return {uid: {"online": False, "lastActiveAt": None} for uid in ids}
    out = {}
    for i, uid in enumerate(ids):
        count, seen = results[i * 3 + 1], results[i * 3 + 2]
        last = None
        if seen:
            try:
                raw = seen.decode() if isinstance(seen, bytes) else seen
                last = datetime.fromtimestamp(float(raw), tz=timezone.utc).isoformat()
            except (TypeError, ValueError):
                last = None
        out[uid] = {"online": bool(count), "lastActiveAt": last}
    return out


def partner_ids(db, user_id) -> list[uuid.UUID]:
    """Everyone this user has an accepted chat with: the only people who see their status."""
    uid = uuid.UUID(str(user_id))
    rows = db.execute(
        select(Conversation.participant_one_id, Conversation.participant_two_id).where(
            or_(Conversation.participant_one_id == uid, Conversation.participant_two_id == uid),
            Conversation.status == "open",
        )
    ).all()
    return [two if one == uid else one for one, two in rows]


def for_conversation(conversation, other_id) -> dict:
    """The other person's status for a chat payload: only once the chat is accepted."""
    if conversation.status != "open" or not other_id:
        return {"online": False, "lastActiveAt": None}
    return status([other_id]).get(str(other_id), {"online": False, "lastActiveAt": None})
