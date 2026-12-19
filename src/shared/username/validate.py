"""Profanity and blocklist validation."""

from __future__ import annotations

from src.shared.moderation.text_filter import is_objectionable_username
from src.shared.username.blocklist import is_blocked


def is_profane(normalized: str) -> bool:
    """Slurs and threats, from the same list as every other text (App Store guideline 1.2):
    the words between dots and underscores, and the unmistakable ones hidden inside the name."""
    return is_objectionable_username(normalized)


def validate_blocked(normalized: str) -> str | None:
    if is_blocked(normalized):
        return "blocked"
    if is_profane(normalized):
        return "blocked"
    return None
