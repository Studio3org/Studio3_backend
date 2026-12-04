"""Answers to "What brings you to Studio 3?" (BACKEND_CHANGES B44, testing fix #15).

People pick one or more. Every answer is kept in `users.roles`, for ranking; `users.role` stays
the one everything else reads, the main answer (decision #15): artist if picked, else
collector, else enthusiast.
"""
from src.shared.constants import ALLOWED_ROLES
from src.shared.utils.app_error import AppError

# The order the main role is chosen in.
_MAIN_ORDER = ("artist", "collector", "enthusiast")


def main_role(roles) -> str:
    """Artist if among [roles], else collector, else enthusiast (also for none)."""
    for role in _MAIN_ORDER[:-1]:
        if role in roles:
            return role
    return "enthusiast"


def _clean(value) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _invalid() -> AppError:
    return AppError(f"Role must be one of: {', '.join(ALLOWED_ROLES)}", 400)


def resolve(body: dict) -> tuple[str, list[str]]:
    """The `role` and `roles` to save from a `PATCH /api/user/me/role` body.

    - `roles` (a list, may be empty): kept in the order sent, duplicates dropped. With any,
      `role` is the main one, whatever `role` says. With none (Skip for now), `role` as sent,
      or enthusiast.
    - No `roles` (older apps): `role` alone, kept as `[role]`.
    """
    role = _clean(body.get("role"))
    if "roles" not in body:
        if role not in ALLOWED_ROLES:
            raise _invalid()
        return role, [role]

    raw = body.get("roles")
    if raw is None:
        raw = []
    if not isinstance(raw, list) or len(raw) > len(ALLOWED_ROLES) * 2:
        raise AppError("roles must be a list of roles.", 400)
    roles: list[str] = []
    for value in raw:
        cleaned = _clean(value)
        if cleaned not in ALLOWED_ROLES:
            raise _invalid()
        if cleaned not in roles:
            roles.append(cleaned)
    if roles:
        return main_role(roles), roles
    if role and role not in ALLOWED_ROLES:
        raise _invalid()
    return role or "enthusiast", []
