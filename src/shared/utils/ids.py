"""Turning an id taken from a URL (or a request body) into a UUID without a 500.

A path like `/api/posts/<post_id>` also matches `/api/posts/feed`; an unguarded
`uuid.UUID("feed")` raised ValueError and the global handler answered 500 "Something went
wrong". A malformed id names nothing, so it is answered exactly like a well-formed id that
names nothing: the module's own not-found error. Modules whose convention is a 400
("Invalid event id.") pass that message and status instead.
"""
import uuid

from src.shared.utils.app_error import AppError


def parse_uuid(raw, message: str, status: int = 404) -> uuid.UUID:
    """`raw` as a UUID, or AppError(message, status) when it is not one.

    Accepts a UUID unchanged, so callers can pass through values that are already parsed.
    """
    if isinstance(raw, uuid.UUID):
        return raw
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError, AttributeError):
        raise AppError(message, status) from None
