"""A token refresh keeps the device's session instead of starting another.

Refresh used to make a new Redis session every time (every 15 minutes of use) and never end
the old one; sessions don't expire, so they piled up for good. Logging out ended only the
newest, and "log out of all devices" scans them all.

Runs without a database or Redis: `pytest tests/unit/test_refresh_keeps_session.py --noconftest`.
"""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import bcrypt
import pytest
from flask import Flask

from src.modules.auth import auth_controller
from src.modules.sessions import session_service
from src.shared.utils.app_error import AppError
from src.shared.utils.jwt_utils import verify_access_token


class _Db:
    def __init__(self, user, log):
        self.user = user
        self.log = log

    def get(self, model, key):
        return self.user if key == self.user.id else None

    def commit(self):
        self.log.append("commit")

    def close(self):
        pass


@pytest.fixture
def world(monkeypatch):
    user = SimpleNamespace(id=uuid.uuid4(), hidden_at=None, deleted_at=None)
    secret = "s" * 64
    old = SimpleNamespace(
        id=uuid.uuid4(), user_id=user.id, session_id="session-1", is_revoked=False,
        expires_at=datetime.now(timezone.utc) + timedelta(days=30),
        hashed_token=auth_controller._hash_refresh_secret(secret),
    )
    state = SimpleNamespace(user=user, old=old, secret=secret, revoked=[], made=[], sessions_created=[],
                            live_sessions={"session-1"}, log=[])
    monkeypatch.setattr(auth_controller, "SessionLocal", lambda: _Db(user, state.log))
    monkeypatch.setattr(auth_controller, "find_by_id", lambda db, token_id: old if token_id == old.id else None)

    def revoke(db, token_id, commit=True):
        state.revoked.append(token_id)
        state.log.append("revoke" + (" commit" if commit else ""))

    monkeypatch.setattr(auth_controller, "revoke_by_id", revoke)

    def create(db, user_id, hashed, session_id, expires_at, commit=True):
        row = SimpleNamespace(id=uuid.uuid4(), user_id=user_id, hashed_token=hashed, session_id=session_id)
        state.made.append(row)
        state.log.append("create" + (" commit" if commit else ""))
        return row

    monkeypatch.setattr(auth_controller, "create_refresh_token", create)
    monkeypatch.setattr(auth_controller, "create_session", lambda *a, **k: state.sessions_created.append(a) or "new")
    monkeypatch.setattr(
        session_service, "find_session",
        lambda session_id: {"userId": str(user.id)} if session_id in state.live_sessions else None,
    )
    monkeypatch.setattr(auth_controller, "auth_user_dict", lambda u: state.log.append("user") or {"username": "kai"})
    return state


def _refresh(cookie):
    app = Flask(__name__)
    with app.test_request_context(headers={"Cookie": f"refreshToken={cookie}"}):
        return auth_controller.refresh()


def test_refresh_keeps_the_session_and_rotates_the_refresh_token(world):
    body, status, cookies = _refresh(f"{world.old.id}.{world.secret}")
    assert status == 200
    assert world.sessions_created == [], "no new Redis session"
    claims = verify_access_token(body["accessToken"])
    assert claims["sessionId"] == "session-1" and claims["sub"] == str(world.user.id)
    # The old refresh token is used up; the new one belongs to the same session.
    assert world.revoked == [world.old.id]
    (made,) = world.made
    assert made.session_id == "session-1"
    assert cookies["set_refresh_cookie"]["value"].startswith(f"{made.id}.")
    assert body["user"] == {"username": "kai"}


def test_the_old_token_is_revoked_and_the_new_one_stored_in_one_commit(world):
    """Revoking used to commit on its own before the new token was stored: if storing failed,
    the device was left with a revoked token and signed out. And the reply read the user after
    a commit had expired it, another trip to the database."""
    _refresh(f"{world.old.id}.{world.secret}")
    assert world.log == ["revoke", "create", "user", "commit"]


def test_a_used_or_wrong_refresh_token_is_refused(world):
    with pytest.raises(AppError) as wrong:
        _refresh(f"{world.old.id}.{'x' * 64}")
    assert wrong.value.status_code == 401
    world.old.is_revoked = True
    with pytest.raises(AppError) as used:
        _refresh(f"{world.old.id}.{world.secret}")
    assert used.value.status_code == 401


def test_a_session_that_was_logged_out_cannot_refresh(world):
    world.live_sessions.clear()
    with pytest.raises(AppError) as error:
        _refresh(f"{world.old.id}.{world.secret}")
    assert error.value.status_code == 401
    assert world.made == []


def test_a_token_hashed_with_bcrypt_before_still_refreshes(world):
    world.old.hashed_token = bcrypt.hashpw(world.secret.encode(), bcrypt.gensalt(rounds=4)).decode()
    _, status, _ = _refresh(f"{world.old.id}.{world.secret}")
    assert status == 200


def test_the_refresh_user_says_what_the_full_profile_says(monkeypatch):
    """`auth_user_dict` is a slice of `user_to_dict`: same keys, same values, so the app
    reads the same account from a refresh as from a login."""
    from src.modules.bids import auction_list_fields
    from src.modules.orders import orders_dao
    from src.modules.pieces import pieces_dao
    from src.modules.social import social_dao
    from src.modules.user import collected, user_serializers
    from src.shared.models.user import User

    for module, name, value in [
        (social_dao, "count_followers", 3), (social_dao, "count_following", 4),
        (social_dao, "count_user_saves", 5), (orders_dao, "count_buyer_collected", 0),
        (collected, "count_artists", 0),
    ]:
        monkeypatch.setattr(module, name, lambda *a, _v=value, **k: _v)
    monkeypatch.setattr(pieces_dao, "list_user_pieces", lambda db, uid: [])
    monkeypatch.setattr(pieces_dao, "list_saved_pieces", lambda db, uid: [])
    monkeypatch.setattr(auction_list_fields, "add_to", lambda db, pairs: None)
    monkeypatch.setattr(user_serializers, "_compute_banner", lambda db, u: None)

    user = User(id=uuid.uuid4(), username="kai", name="Kai", email="kai@example.com", image="https://m/k.jpg",
                email_verified=True, onboarding_complete=True, role="artist", roles=["artist", "collector"],
                seller_enabled=True, is_admin=False, terms_version="2026-01", privacy_version="2026-01",
                terms_accepted_at=datetime(2026, 1, 2, tzinfo=timezone.utc), theme_preference="dark",
                account_state="active")
    light = user_serializers.auth_user_dict(user)
    full = user_serializers.user_to_dict(None, user)
    assert {k: full[k] for k in light} == light
    assert "savedPieces" not in light and "followersCount" not in light


def test_new_refresh_secrets_are_sha256_and_old_bcrypt_ones_still_match():
    secret = "a" * 64
    hashed = auth_controller._hash_refresh_secret(secret)
    assert hashed.startswith("sha256$") and len(hashed) <= 255
    assert auth_controller._hash_refresh_secret(secret) == hashed, "the same secret, the same hash"
    assert auth_controller._refresh_secret_matches(secret, hashed)
    assert not auth_controller._refresh_secret_matches("b" * 64, hashed)
    old = bcrypt.hashpw(secret.encode(), bcrypt.gensalt(rounds=4)).decode()
    assert auth_controller._refresh_secret_matches(secret, old)
    assert not auth_controller._refresh_secret_matches("b" * 64, old)
    assert not auth_controller._refresh_secret_matches(secret, "garbage")
