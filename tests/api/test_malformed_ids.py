"""A malformed id in a URL is the caller's mistake, never a server error.

`GET /api/posts/feed` used to answer 500: the `/<post_id>` rule swallowed "feed" and the
controller ran `uuid.UUID("feed")` unguarded. This sweeps every rule in the app whose path
takes an id segment, fills each id with junk, and asserts nothing answers 5xx — so a route
added later without a guard fails here instead of in production.

Each module keeps its own convention: most answer 404 "<thing> not found."; events and
shipping already answered 400 "Invalid <thing> id." and still do.
"""
import uuid
from datetime import datetime, timezone

import pytest

from src.modules.admin.admin_auth import SESSION_STARTED_KEY, SESSION_USER_KEY
from tests.factories import make_user

BAD_IDS = ("feed", "123", "not-a-uuid")

# Path params that name a UUID. Usernames, storage keys, Apple pass ids and ticket codes are
# free text by design, so they are filled with something harmless instead. Payment-method ids
# are Stripe's (pm_...), not ours.
_ID_PARAMS = {
    "post_id", "piece_id", "series_id", "event_id", "order_id", "conversation_id",
    "inquiry_id", "report_id", "refund_id", "collection_id", "target_id", "comment_id",
    "notification_id", "address_id", "quote_id", "type_id",
}
_FREE_TEXT = {
    "username": "nobody_here", "target_type": "piece", "code": "ABC",
    "device_id": "dev", "pass_type_id": "pass.x", "serial": "s", "name": "x.png",
    "key": "a/b.png", "payment_method_id": "pm_x",
}


def _id_rules(app):
    rules = []
    for rule in app.url_map.iter_rules():
        if rule.endpoint == "static" or not (set(rule.arguments) & _ID_PARAMS):
            continue
        for method in sorted((rule.methods or set()) - {"HEAD", "OPTIONS"}):
            rules.append((method, rule))
    return rules


def _build(rule, bad: str) -> str:
    values = {arg: (bad if arg in _ID_PARAMS else _FREE_TEXT.get(arg, "x"))
              for arg in rule.arguments}
    path = rule.rule
    for arg, value in values.items():
        path = path.replace(f"<{arg}>", value)
        # Converters, e.g. <path:key>.
        for conv in ("path", "string", "int"):
            path = path.replace(f"<{conv}:{arg}>", value)
    return path


def _plausible_body() -> dict:
    """Enough of a body that routes which validate the body before the id get to the id."""
    from src.shared.models.report import REPORT_REASONS

    return {
        "addressId": str(uuid.uuid4()), "amountCents": 100_000, "extraDays": 1,
        "paymentMethodId": "pm_x", "reason": sorted(REPORT_REASONS)[0], "body": "hi",
        "pieceId": str(uuid.uuid4()), "muted": True, "name": "x", "targetType": "piece",
        "targetId": str(uuid.uuid4()), "status": "cancelled",
    }


@pytest.mark.parametrize("plausible", [False, True], ids=["empty-body", "plausible-body"])
@pytest.mark.parametrize("bad", BAD_IDS)
def test_no_id_route_answers_5xx_for_a_malformed_id(
    db, client, auth_headers, stripe_enabled, bad, plausible,
):
    # stripe_enabled: otherwise the payment routes stop at 503 "not configured" before they
    # ever look at the id.
    admin = make_user(db, is_admin=True, seller=True)
    headers = auth_headers(admin)
    with client.session_transaction() as session:
        session[SESSION_USER_KEY] = str(admin.id)
        session[SESSION_STARTED_KEY] = datetime.now(timezone.utc).timestamp()

    rules = _id_rules(client.application)
    assert len(rules) > 100  # the sweep is actually sweeping

    body = _plausible_body() if plausible else {}
    failures = []
    for method, rule in rules:
        path = _build(rule, bad)
        response = client.open(path, method=method, headers=headers, json=body)
        if response.status_code >= 500:
            failures.append(f"{method} {path} -> {response.status_code}")
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize("bad", BAD_IDS)
@pytest.mark.parametrize("path, status", [
    ("/api/posts/{bad}", 404),
    ("/api/pieces/{bad}", 404),
    ("/api/series/{bad}", 404),
    ("/api/orders/{bad}", 404),
    ("/api/collections/{bad}", 404),
    ("/api/conversations/{bad}", 404),
    ("/api/inquiries/{bad}", 404),
    ("/api/events/{bad}", 400),
])
def test_the_common_detail_routes_keep_their_module_convention(
    db, client, auth_headers, path, status, bad,
):
    headers = auth_headers(make_user(db))
    response = client.get(path.format(bad=bad), headers=headers)
    assert response.status_code == status, response.get_json()
