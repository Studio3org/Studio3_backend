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
    def __init__(self, user):
        self.user = user

    def get(self, model, key):
        return self.user if key == self.user.id else None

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
                            live_sessions={"session-1"})
    monkeypatch.setattr(auth_controller, "SessionLocal", lambda: _Db(user))
    monkeypatch.setattr(auth_controller, "find_by_id", lambda db, token_id: old if token_id == old.id else None)
    monkeypatch.setattr(auth_controller, "revoke_by_id", lambda db, token_id: state.revoked.append(token_id))

    def create(db, user_id, hashed, session_id, expires_at):
        row = SimpleNamespace(id=uuid.uuid4(), user_id=user_id, hashed_token=hashed, session_id=session_id)
        state.made.append(row)
        return row

    monkeypatch.setattr(auth_controller, "create_refresh_token", create)
    monkeypatch.setattr(auth_controller, "create_session", lambda *a, **k: state.sessions_created.append(a) or "new")
    monkeypatch.setattr(
        session_service, "find_session",
        lambda session_id: {"userId": str(user.id)} if session_id in state.live_sessions else None,
    )
    monkeypatch.setattr(auth_controller, "user_to_dict", lambda db, u: {"username": "kai"})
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
