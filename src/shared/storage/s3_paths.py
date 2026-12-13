"""S3 path helpers."""

from __future__ import annotations

import mimetypes
import re
import uuid

PURPOSE_DIRS = {
    "profile": "profile",
    "cover": "cover",
    "piece": "pieces",
    "post": "posts",
    "chat": "chat",
    "event": "events",
    # Photos for a report-an-issue (damage claims, 064).
    "dispute": "disputes",
}


def ext_for_content_type(content_type: str) -> str:
    ext = mimetypes.guess_extension(content_type.split(";")[0].strip()) or ".bin"
    if ext == ".jpe":
        ext = ".jpg"
    return ext.lstrip(".")


def user_key(username: str, *parts: str) -> str:
    return "/".join([username.lower(), *parts])


def build_media_key(
    username: str,
    purpose: str,
    content_type: str,
    content_id: str | None = None,
) -> str:
    ext = ext_for_content_type(content_type)
    folder = PURPOSE_DIRS.get(purpose, purpose)
    if purpose in ("profile", "cover"):
        # A new name for every upload (BACKEND_CHANGES B42, testing fix #9). This was one
        # fixed object per user, so a second photo came back with the first one's URL and every
        # cache (the app's, a CDN's) went on showing the first. The photo a new one replaces is
        # deleted once the profile saves it (`delete_replaced_profile_media`), so they still
        # don't pile up.
        #
        # Event covers have their own purpose: they once used `cover`, and every event a host
        # published overwrote their profile banner and showed it as the event's own.
        filename = "avatar" if purpose == "profile" else "banner"
        return user_key(username, folder, f"{filename}-{uuid.uuid4().hex[:12]}.{ext}")
    cid = content_id or str(uuid.uuid4())
    return user_key(username, folder, cid, f"original.{ext}")


# A profile photo or cover named per upload (above). The fixed names from before (avatar.jpg,
# banner.jpg) don't match: old events may still show a banner as their cover, so those are
# never deleted.
_PER_UPLOAD_PROFILE_KEY = re.compile(r"^(profile/avatar|cover/banner)-[0-9a-f]{12}\.(jpe?g|png|webp)$")


def replaceable_profile_key(username: str, key: str | None) -> bool:
    """True for a profile photo or cover of [username]'s that was named per upload: one that
    can be deleted once a new one takes its place."""
    prefix = f"{username.lower()}/"
    return bool(key) and key.startswith(prefix) and bool(_PER_UPLOAD_PROFILE_KEY.match(key[len(prefix):]))


def public_url(base_url: str, key: str) -> str:
    return f"{base_url.rstrip('/')}/{key}"
