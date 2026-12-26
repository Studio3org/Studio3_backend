"""Telling the Studio 3 team about terms that aren't on the lists.

Two ways a term reaches the team, both by email (no table: the team reviews and edits
piece_terms.py):
- "Can't find it? Let us know." under Medium or Style (POST /api/catalog/term-requests).
- An artist's own material saved on a piece; each new one once (Redis remembers what was
  sent, so the same "Hand-ground pigment" on ten pieces is one email).
"""
from __future__ import annotations

import os
from html import escape

from src.shared.utils.logger import get_logger

logger = get_logger(__name__)

LISTS = {"medium": "Medium", "style": "Style", "material": "Materials"}
_SEEN_KEY = "catalog:own_materials_sent"


def team_email() -> str:
    return (os.getenv("TEAM_EMAIL") or "support@studio-3.co").strip()


def _send(subject: str, lines: list[str]) -> None:
    from src.shared.notification.email_service import send_email

    body = "".join(f"<p style='margin:0 0 12px;'>{line}</p>" for line in lines)
    html = ("<!DOCTYPE html><html><head><meta charset='utf-8'><title>"
            f"{escape(subject)}</title></head><body style='font-family: sans-serif; padding: 20px;'>"
            f"{body}</body></html>")
    try:
        send_email(team_email(), subject, html)
    except Exception as e:  # never fails the artist's request
        logger.warning("Could not email the team about %r: %s", subject, e)


def request_term(list_name: str, term: str, username: str | None) -> None:
    """An artist couldn't find a medium or style (or material) on the list."""
    _send(f"Missing {LISTS[list_name].lower()}: {term}", [
        f"<strong>{escape(term)}</strong> isn't on the {escape(LISTS[list_name])} list.",
        f"Asked by @{escape(username or 'unknown')} from the app. Add it to "
        "src/modules/catalog/piece_terms.py if it belongs.",
    ])


def _unseen(names: list[str]) -> list[str]:
    """The names not emailed before. With Redis down every name counts as new: an extra email
    beats a missed one."""
    try:
        from src.shared.config.redis_client import get_redis_client

        client = get_redis_client()
        return [name for name in names if client.sadd(_SEEN_KEY, name.lower())]
    except Exception:
        return names


def report_own_materials(names: list[str], *, username: str | None, piece_id) -> None:
    """Materials an artist added themselves, saved on piece `piece_id`."""
    new = _unseen(names)
    if not new:
        return
    listed = "".join(f"<li>{escape(name)}</li>" for name in new)
    _send(f"New material{'s' if len(new) > 1 else ''} to review: {', '.join(new)}", [
        f"@{escape(username or 'unknown')} added their own material{'s' if len(new) > 1 else ''} "
        f"to piece {escape(str(piece_id))}:",
        f"<ul style='margin:0;'>{listed}</ul>",
        "Add any that belong to src/modules/catalog/piece_terms.py.",
    ])
