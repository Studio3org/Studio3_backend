"""/api/catalog: the medium, style and materials lists, and "Can't find it? Let us know."."""
import uuid

from flask import Blueprint, g, request

from src.middlewares.auth_middleware import auth_required
from src.shared.moderation.text_filter import is_objectionable
from src.shared.utils.api_response import success_response
from src.shared.utils.app_error import AppError
from src.shared.utils.async_handler import async_handler
from src.shared.utils.rate_limit import rate_limit
from src.modules.catalog import piece_terms, term_requests

catalog_bp = Blueprint("catalog", __name__)

# Requests from one artist per hour.
TERM_REQUESTS_PER_HOUR = 10


@catalog_bp.get("/piece-terms")
def get_piece_terms():
    """The lists, open to anyone (guests browse; the app caches them). An hour in caches, so a
    changed list reaches the app the same day."""
    resp, _ = success_response("Piece terms.", piece_terms.as_json(), 200, image_sizes=False)
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp, 200


def _username(user_id: str):
    """For the team's email; a lookup that fails just leaves the name out."""
    from src.shared.config.database import SessionLocal
    from src.modules.user.user_dao import get_user_by_id

    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(user_id))
        return user.username if user else None
    except Exception:
        return None
    finally:
        db.close()


@catalog_bp.post("/term-requests")
@auth_required
@async_handler
def post_term_request():
    body = request.get_json(silent=True) or {}
    list_name = body.get("list")
    term = body.get("term")
    if list_name not in term_requests.LISTS:
        raise AppError("list must be medium, style or material.", 400)
    if not isinstance(term, str) or not " ".join(term.split()):
        raise AppError("Tell us what's missing.", 400)
    term = " ".join(term.split())
    if len(term) > piece_terms.MAX_TERM_LENGTH:
        raise AppError(f"Keep it to {piece_terms.MAX_TERM_LENGTH} characters.", 400)
    if is_objectionable(term):
        raise AppError("That can't be sent.", 400)
    rate_limit(f"term_request:{g.user['id']}", TERM_REQUESTS_PER_HOUR, 3600)
    term_requests.request_term(list_name, term, _username(g.user["id"]))
    resp, _ = success_response("Thanks. We'll take a look.", {"received": True}, 202)
    return resp, 202
